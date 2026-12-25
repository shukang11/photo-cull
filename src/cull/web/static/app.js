// 页面只做三件事：看照片、标不要/保护、在待删清单里二次确认后同盘隔离或放回（绝不直接删除原片）。
// 默认进入看片暗房；100% 缩放使用 /full 的原图像素。
// 标定模式（`cull review --calibrate`）才露出分组反馈与信号表态；日常页面保持零术语。
// 轨迹（focus / mark / filter / diagnostic）只写本地库，供 cull report 读；本页不外发任何东西。
// 状态全部存在 SQLite 里（不用 localStorage）。

const GRID_SIZE = 160;
const STAGE_SIZE = 1600;
const STRIP_SIZE = 160;
const STRIP_RADIUS = 6;
const ZOOM_MIN = 1.0;
const ZOOM_MAX = 6.0;
const ZOOM_DEFAULT_ENTER = 2.5;
const DAY_NAMES = ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"];
const GROUP_FEEDBACK = { mismerge: "合错了", missed: "漏合了" };
const CALIBRATE = document.body.dataset.calibrate === "1";

const SIGNAL_LABELS = {
  sharpness: { icon: "◍", name: "糊" },
  highlight_clip: { icon: "☀", name: "过曝" },
  shadow_clip: { icon: "☾", name: "欠曝" },
};
const PLACE_SOURCE_LABELS = {
  gps: "GPS",
  folder: "目录",
  manual: "手工",
};
const SHORTCUT_STORAGE_KEY = "cull.shortcuts.v1";
const THEME_STORAGE_KEY = "cull:theme";
const LAUNCH_TRANSITION_STORAGE_KEY = "cull:launch-transition";
const VISITED_LIBS_STORAGE_KEY = "cull:visited-libs.v1";
const MEDIA_MUTED_STORAGE_KEY = "cull:media-muted";
const GRID_VIDEO_PREVIEW_STORAGE_KEY = "cull:grid-video-preview";
const COMPARE_SORT_STORAGE_KEY = "cull:compare-sort";
const DEFAULT_LAUNCH_TRANSITION = "iris-relay"; // "iris-relay"（接力光圈破框） | "matrix"（纯点阵显影）
const VIEW_TO_HASH = {
  overview: "#/overview",
  review: "#/review",
  grid: "#/album",
  trash: "#/trash",
  library: "#/library",
};
const HASH_TO_VIEW = {
  "#/overview": "overview",
  "#/review": "review",
  "#/album": "grid",
  "#/grid": "grid",
  "#/trash": "trash",
  "#/library": "library",
};
const DEFAULT_SHORTCUTS = { drop: "x", lock: "a", star: "s" };
const RESERVED_SHORTCUT_KEYS = new Set([
  "arrowleft", "arrowright", "arrowup", "arrowdown",
  "enter", "escape", "tab", " ", "backspace", "delete",
]);

function loadShortcuts() {
  try {
    const raw = window.localStorage.getItem(SHORTCUT_STORAGE_KEY);
    if (!raw) return { ...DEFAULT_SHORTCUTS };
    const parsed = JSON.parse(raw);
    // 将旧版未修改过的默认键位（不要 C / 保护 A / 星标 S）平滑迁移到 X
    if (
      parsed &&
      String(parsed.drop || "").toLowerCase() === "c" &&
      String(parsed.lock || "").toLowerCase() === "a" &&
      String(parsed.star || "").toLowerCase() === "s"
    ) {
      const migrated = { ...DEFAULT_SHORTCUTS };
      saveShortcuts(migrated);
      return migrated;
    }
    const merged = { ...DEFAULT_SHORTCUTS };
    for (const kind of Object.keys(DEFAULT_SHORTCUTS)) {
      const value = typeof parsed[kind] === "string" ? parsed[kind].toLowerCase() : "";
      if (value.length === 1 && !RESERVED_SHORTCUT_KEYS.has(value)) merged[kind] = value;
    }
    return merged;
  } catch {
    return { ...DEFAULT_SHORTCUTS };
  }
}

function saveShortcuts(shortcuts) {
  try {
    window.localStorage.setItem(SHORTCUT_STORAGE_KEY, JSON.stringify(shortcuts));
  } catch {
    // 隐私模式等禁用存储时静默回退到内存态
  }
}

function loadTheme() {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    return stored === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}

function loadMediaMuted() {
  try {
    const stored = window.localStorage.getItem(MEDIA_MUTED_STORAGE_KEY);
    return stored === "0" ? false : true;
  } catch {
    return true;
  }
}

function saveMediaMuted(muted) {
  try {
    window.localStorage.setItem(MEDIA_MUTED_STORAGE_KEY, muted ? "1" : "0");
  } catch {
    // 隐私模式等禁用存储时静默回退到内存态
  }
}

function loadGridVideoPreviewMode() {
  try {
    const stored = window.localStorage.getItem(GRID_VIDEO_PREVIEW_STORAGE_KEY);
    return stored === "hover" ? "hover" : "viewport";
  } catch {
    return "viewport";
  }
}

function saveGridVideoPreviewMode(mode) {
  try {
    window.localStorage.setItem(GRID_VIDEO_PREVIEW_STORAGE_KEY, mode === "hover" ? "hover" : "viewport");
  } catch {
    // 隐私模式等禁用存储时静默回退到内存态
  }
}

function loadCompareSort() {
  try {
    const stored = window.localStorage.getItem(COMPARE_SORT_STORAGE_KEY);
    return stored === "sharpness" ? "sharpness" : "time";
  } catch {
    return "time";
  }
}

function saveCompareSort(mode) {
  try {
    window.localStorage.setItem(COMPARE_SORT_STORAGE_KEY, mode === "sharpness" ? "sharpness" : "time");
  } catch {
    // 隐私模式等禁用存储时静默回退到内存态
  }
}

function isVideoPhoto(photo) {
  return Boolean(photo && photo.media_kind === "video");
}

function isVideoAvailable() {
  if (state.session && typeof state.session.video_available === "boolean") {
    return state.session.video_available;
  }
  if (state.workspace && typeof state.workspace.video_available === "boolean") {
    return state.workspace.video_available;
  }
  return false;
}

function formatDuration(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms)) || Number(ms) < 0) return "";
  const num = Number(ms);
  const totalSec = num > 0 ? Math.max(1, Math.round(num / 1000)) : 0;
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function formatSeekOffset(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms)) || Number(ms) < 0) return "";
  const totalSec = Math.floor(Number(ms) / 1000);
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (h > 0) return `@${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `@${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function formatTrimClock(ms) {
  const total = Math.max(0, Math.round(Number(ms) || 0));
  const totalSec = Math.floor(total / 1000);
  const tenths = Math.floor((total % 1000) / 100);
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  const base = h > 0
    ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
    : `${m}:${String(s).padStart(2, "0")}`;
  return `${base}.${tenths}`;
}

function videoExtLabel(path) {
  const name = shortName(path || "");
  const dot = name.lastIndexOf(".");
  if (dot < 0 || dot === name.length - 1) return "VIDEO";
  return name.slice(dot + 1).toUpperCase();
}

function loadLaunchTransition() {
  try {
    const stored = window.localStorage.getItem(LAUNCH_TRANSITION_STORAGE_KEY);
    return stored === "matrix" || stored === "iris-relay" ? stored : DEFAULT_LAUNCH_TRANSITION;
  } catch {
    return DEFAULT_LAUNCH_TRANSITION;
  }
}

function applyLaunchTransition(mode, persist = false) {
  const next = mode === "matrix" ? "matrix" : "iris-relay";
  document.body.dataset.launchTransition = next;
  if (persist) {
    try {
      window.localStorage.setItem(LAUNCH_TRANSITION_STORAGE_KEY, next);
    } catch {
      // 隐私模式等禁用存储时静默回退到内存态
    }
  }
  return next;
}

window.__cullSetLaunchTransition = (mode) => applyLaunchTransition(mode, true);
applyLaunchTransition(loadLaunchTransition(), false);

function applyTheme(theme, persist = false) {
  const next = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // 隐私模式等禁用存储时静默回退到内存态
    }
  }
  const btn = el("theme-toggle");
  const icon = el("theme-toggle-icon");
  const label = el("theme-toggle-label");
  const isLight = next === "light";
  const tip = isLight ? "切换到暗黑模式" : "切换到日光模式";
  if (icon) icon.setAttribute("href", isLight ? "#icon-moon" : "#icon-sun");
  if (label) label.textContent = isLight ? "暗黑" : "日光";
  if (btn) {
    btn.title = tip;
    btn.setAttribute("aria-label", tip);
  }
  const launchBtn = el("launch-theme-toggle");
  const launchIcon = el("launch-theme-icon");
  const launchLabel = el("launch-theme-label");
  if (launchIcon) launchIcon.setAttribute("href", isLight ? "#icon-moon" : "#icon-sun");
  if (launchLabel) launchLabel.textContent = isLight ? "暗黑" : "日光";
  if (launchBtn) {
    launchBtn.title = tip;
    launchBtn.setAttribute("aria-label", tip);
  }
}

const state = {
  session: null,
  overview: null,
  workspaceLoaded: document.body.dataset.loaded === "1",
  workspace: null,
  launchBusy: false,
  activeView: document.body.dataset.loaded === "1" ? "review" : "launch", // "launch" | "overview" | "review" | "grid" | "trash" | "library"
  wbFilter: "all", // "all" | "unreviewed"
  wbSessionSeenGroupIds: new Set(),
  onlyUnviewed: false,
  onlyUndone: false,
  onlyStarred: false,
  onlyFlagged: false,
  albumDay: null,
  albumFlag: null,
  albumReason: null,
  albumMedia: null,
  searchQuery: "",
  searchResult: null,
  searchBusy: false,
  searchIncludeWeak: false,
  searchIndexStatus: null,
  searchIndexTimer: null,
  searchPendingRequery: false,
  pendingSeekMs: null,
  trimSavedById: {},
  trimPreview: null,
  scrubberDragging: false,
  trimHandleDragging: false,
  trimHandleKind: null,
  trimDragRange: null,
  mediaMuted: loadMediaMuted(),
  gridVideoPreview: loadGridVideoPreviewMode(),
  compatAbort: null,
  mediaToken: 0,
  liveHoverTimer: null,
  liveHolding: false,
  liveHovering: false,
  compareLayoutPref: "auto", // "auto" | 1 | 2 | 4
  compareGroupLayout: null, // 当前组锁定的网格数（2 | 4），避免同组内突然 2x2 -> 1x2 跳变
  compareSort: loadCompareSort(), // "time" | "sharpness"
  compareGroupId: null,
  compareSlots: [],
  compareFocusedSlot: 0,
  compareManualSwapId: null,
  pendingComparePreferId: null,
  zoomScale: 1.0,
  zoomPan: { x: 0, y: 0 },
  compareSlotOffsets: new Map(),
  pickUndo: null,
  diagnostic: false,
  focus: null, // {groupId, index}
  stripInitialized: false,
  pendingNav: null, // {dir: -1 | 0 | 1, crossedGroup: boolean}
  queueOpen: false,
  zoom: false,
  info: false,
  batch: null,
  doneDismissed: false,
  resumed: false,
  batches: [],
  shortcuts: loadShortcuts(),
  listeningShortcut: null,
};

const clusterEls = new Map();
const dayEls = new Map();
const queueEls = new Map();
const pendingViews = new Set();
let viewWrites = Promise.resolve();

const el = (id) => document.getElementById(id);

function thumbUrl(photoId, size) {
  return `/thumbs/${photoId}?size=${size}`;
}

// 缩略图延迟到容器真的可见再下载，避免隐藏网格抢占连接池导致审片大图排队。
function deferThumb(image, url, visible) {
  image.dataset.thumb = url;
  if (visible) image.src = url;
}

function hydrateThumbs(root) {
  for (const image of root.querySelectorAll("img[data-thumb]")) {
    if (!image.getAttribute("src")) image.src = image.dataset.thumb;
  }
}

// 胶片条低并发预取：暗房相邻视频优先插队，相册视口与首屏少量视频空闲预热。
const FILMSTRIP_PREFETCH_CONCURRENCY = 2;
const filmstripPrefetched = new Set();
const filmstripInflight = new Set();
const filmstripQueue = [];
const filmstripQueued = new Set();

function pumpFilmstripPrefetch() {
  while (
    filmstripInflight.size < FILMSTRIP_PREFETCH_CONCURRENCY
    && filmstripQueue.length > 0
  ) {
    const photoId = filmstripQueue.shift();
    filmstripQueued.delete(photoId);
    if (filmstripPrefetched.has(photoId) || filmstripInflight.has(photoId)) continue;
    filmstripInflight.add(photoId);
    const img = new Image();
    img.decoding = "async";
    let settled = false;
    const settle = () => {
      if (settled) return;
      settled = true;
      filmstripInflight.delete(photoId);
      filmstripPrefetched.add(photoId);
      pumpFilmstripPrefetch();
    };
    img.onload = settle;
    img.onerror = settle;
    img.src = `/thumbs/${photoId}/filmstrip`;
  }
}

function enqueueFilmstripPrefetch(photoIds, { priority = false } = {}) {
  const unique = [];
  for (const raw of photoIds || []) {
    const photoId = Number(raw);
    if (!Number.isFinite(photoId) || photoId <= 0) continue;
    if (
      filmstripPrefetched.has(photoId)
      || filmstripInflight.has(photoId)
      || filmstripQueued.has(photoId)
      || unique.includes(photoId)
    ) continue;
    unique.push(photoId);
  }
  if (!unique.length) return;
  if (priority) {
    for (let i = unique.length - 1; i >= 0; i -= 1) {
      filmstripQueue.unshift(unique[i]);
      filmstripQueued.add(unique[i]);
    }
  } else {
    for (const photoId of unique) {
      filmstripQueue.push(photoId);
      filmstripQueued.add(photoId);
    }
  }
  pumpFilmstripPrefetch();
}

let darkroomFilmstripTimer = null;
let darkroomFilmstripIdle = null;

function cancelDarkroomFilmstripPrefetch() {
  if (darkroomFilmstripTimer !== null) {
    window.clearTimeout(darkroomFilmstripTimer);
    darkroomFilmstripTimer = null;
  }
  if (darkroomFilmstripIdle !== null) {
    if (typeof window.cancelIdleCallback === "function") {
      window.cancelIdleCallback(darkroomFilmstripIdle);
    }
    darkroomFilmstripIdle = null;
  }
}

function queueAdjacentFilmstripPrefetch() {
  const photo = focusedPhoto();
  if (!photo || state.activeView !== "review") return;
  const flat = [];
  for (const group of reviewGroups()) {
    for (const item of group.photos || []) flat.push(item);
  }
  const index = flat.findIndex((item) => item && item.id === photo.id);
  if (index < 0) return;
  const adjacent = [];
  for (const delta of [1, 2, -1]) {
    const target = flat[index + delta];
    if (target && isVideoPhoto(target)) adjacent.push(target.id);
  }
  if (adjacent.length) enqueueFilmstripPrefetch(adjacent, { priority: true });
}

function scheduleAdjacentFilmstripPrefetch() {
  cancelDarkroomFilmstripPrefetch();
  if (state.activeView !== "review") return;
  const run = () => {
    darkroomFilmstripTimer = null;
    darkroomFilmstripIdle = null;
    if (state.activeView !== "review") return;
    queueAdjacentFilmstripPrefetch();
  };
  if (typeof window.requestIdleCallback === "function") {
    darkroomFilmstripIdle = window.requestIdleCallback(run, { timeout: 300 });
  } else {
    darkroomFilmstripTimer = window.setTimeout(run, 60);
  }
}

const gridFilmstripPending = new Set();
let gridFilmstripTimer = null;
let gridFilmstripIdle = null;

function cancelGridFilmstripPrefetch() {
  if (gridFilmstripTimer !== null) {
    window.clearTimeout(gridFilmstripTimer);
    gridFilmstripTimer = null;
  }
  if (gridFilmstripIdle !== null) {
    if (typeof window.cancelIdleCallback === "function") {
      window.cancelIdleCallback(gridFilmstripIdle);
    }
    gridFilmstripIdle = null;
  }
  gridFilmstripPending.clear();
}

function scheduleGridFilmstripPrefetch(photoIds) {
  if (state.activeView !== "grid") return;
  const ids = Array.isArray(photoIds) ? photoIds : [photoIds];
  for (const raw of ids) {
    const photoId = Number(raw);
    if (!Number.isFinite(photoId) || photoId <= 0) continue;
    if (
      filmstripPrefetched.has(photoId)
      || filmstripInflight.has(photoId)
      || filmstripQueued.has(photoId)
    ) continue;
    gridFilmstripPending.add(photoId);
  }
  if (!gridFilmstripPending.size) return;
  if (gridFilmstripTimer !== null || gridFilmstripIdle !== null) return;
  const flush = () => {
    gridFilmstripTimer = null;
    gridFilmstripIdle = null;
    if (state.activeView !== "grid") {
      gridFilmstripPending.clear();
      return;
    }
    const batch = [...gridFilmstripPending];
    gridFilmstripPending.clear();
    if (batch.length) enqueueFilmstripPrefetch(batch, { priority: false });
  };
  if (typeof window.requestIdleCallback === "function") {
    gridFilmstripIdle = window.requestIdleCallback(flush, { timeout: 400 });
  } else {
    gridFilmstripTimer = window.setTimeout(flush, 60);
  }
}

function scheduleInitialGridFilmstripPrefetch() {
  if (state.activeView !== "grid") return;
  const ids = [...document.querySelectorAll("#timeline .photo.is-video")]
    .slice(0, 3)
    .map((card) => card.dataset.photo)
    .filter(Boolean);
  if (ids.length) scheduleGridFilmstripPrefetch(ids);
}

const toastStack = document.querySelector(".toast-stack");
const gridHead = document.querySelector("#grid-view .view-head");
function syncStickyOffsets() {
  const toastH = toastStack ? toastStack.getBoundingClientRect().height : 0;
  const headH = gridHead && !el("grid-view").hidden ? gridHead.getBoundingClientRect().height : 58;
  document.documentElement.style.setProperty("--toast-h", `${toastH}px`);
  document.documentElement.style.setProperty("--grid-head", `${headH}px`);
}
window.addEventListener("resize", syncStickyOffsets);
if (typeof ResizeObserver !== "undefined") {
  const observer = new ResizeObserver(syncStickyOffsets);
  if (toastStack) observer.observe(toastStack);
  if (gridHead) observer.observe(gridHead);
}

// ------------------------------------------------------------------ 试用轨迹

const trace = {
  sessionId: newSessionId(),
  seq: 0,
  queue: [],
  flushing: false,
};

function newSessionId() {
  const raw = typeof crypto !== "undefined" && crypto.randomUUID
    ? crypto.randomUUID()
    : `f${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return raw.toLowerCase();
}

function record(kind, data = {}) {
  trace.seq += 1;
  trace.queue.push({
    seq: trace.seq,
    client_ms: Date.now(),
    kind,
    cluster_id: data.clusterId ?? null,
    photo_id: data.photoId ?? null,
    payload: data.payload ?? {},
  });
  if (trace.queue.length >= 20) flushTrace();
}

function recordInteraction(type, fields = {}) {
  const group = focusedGroup();
  const photo = focusedPhoto();
  const inCompare = isCompareActive(group);
  const mode = inCompare ? "compare" : "single";
  const layout = inCompare ? effectiveCompareCount(group) : 1;
  record("note", {
    clusterId: group ? group.id : null,
    photoId: photo ? photo.id : null,
    payload: { type, mode, layout, ...fields },
  });
}

async function flushTrace() {
  if (trace.flushing || !trace.queue.length) return;
  trace.flushing = true;
  const batch = trace.queue.splice(0, trace.queue.length);
  try {
    const response = await fetch(`/api/trials/${trace.sessionId}/events`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ events: batch }),
    });
    if (!response.ok) throw new Error(`trail ${response.status}`);
  } catch (error) {
    console.warn("轨迹未保存", error);
  }
  trace.flushing = false;
}

function flushTraceOnExit() {
  if (!state.workspaceLoaded) return;
  record("session_end");
  if (!trace.queue.length || typeof navigator.sendBeacon !== "function") return;
  const blob = new Blob([JSON.stringify({ events: trace.queue })], {
    type: "application/json",
  });
  navigator.sendBeacon(`/api/trials/${trace.sessionId}/events`, blob);
  trace.queue = [];
}

setInterval(flushTrace, 3000);
window.addEventListener("pagehide", flushTraceOnExit);

async function api(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("无法连接本地 Cull 服务，请确认终端中的 cull 仍在运行");
  }
  if (!response.ok) {
    const body = await response.json();
    const error = new Error(body.detail || `请求失败：${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

// ------------------------------------------------------------------ 数据视图

function groups() {
  return (state.session && state.session.groups) || [];
}

function visibleGroups() {
  return groups().filter((g) =>
    (!state.onlyUnviewed || reviewOf(g.id) !== "done") &&
    (!state.onlyUndone || g.decided < g.size) &&
    (!state.onlyStarred || g.photos.some((p) => p.marks.includes("star"))) &&
    (!state.onlyFlagged || g.photos.some((p) => p.signals.length > 0)) &&
    (!state.albumDay || groupDay(g) === state.albumDay) &&
    (!state.albumReason || (g.reason === state.albumReason && g.size > 1)) &&
    (!state.albumFlag || g.photos.some((p) => (p.signals || []).some((s) => s.signal === state.albumFlag))) &&
    (!state.albumMedia || g.photos.some((p) => (p.media_kind || "photo") === state.albumMedia)));
}

function reviewGroups() {
  const all = groups();
  if (state.wbFilter === "all") return all;
  return all.filter((g) => reviewOf(g.id) !== "done" || state.wbSessionSeenGroupIds.has(g.id));
}

function activeList() {
  return state.activeView === "review" ? reviewGroups() : visibleGroups();
}

function findGroup(groupId) {
  return groups().find((g) => g.id === groupId) || null;
}

function focusedGroup() {
  if (!state.focus) return null;
  return findGroup(state.focus.groupId);
}

function focusedPhoto() {
  const group = focusedGroup();
  if (!group) return null;
  return group.photos[Math.min(state.focus.index, group.photos.length - 1)] || null;
}

function groupDay(group) {
  return group.started_at ? group.started_at.slice(0, 10) : "no-time";
}

function dayLabel(day) {
  if (day === "no-time") return "未记录日期";
  const parsed = new Date(`${day}T00:00:00`);
  return `${day} ${DAY_NAMES[parsed.getDay()]}`;
}

function dayStats(list) {
  const decided = list.reduce((sum, g) => sum + g.decided, 0);
  const size = list.reduce((sum, g) => sum + g.size, 0);
  return `${list.length} 组 · 已标 ${decided}/${size}`;
}

function groupsByDay() {
  const map = new Map();
  for (const group of visibleGroups()) {
    const day = groupDay(group);
    if (!map.has(day)) map.set(day, []);
    map.get(day).push(group);
  }
  return map;
}

function droppedEntries() {
  const entries = [];
  for (const group of groups()) {
    for (const photo of group.photos) {
      if (photo.decision === "drop") {
        entries.push({ photo_id: photo.id, cluster_id: group.id, path: photo.path });
      }
    }
  }
  return entries.sort((a, b) => a.photo_id - b.photo_id);
}

function trimDurationMs(photo) {
  if (!photo) return null;
  const duration = Number(photo.duration_ms);
  return Number.isFinite(duration) && duration > 0 ? duration : null;
}

function trimmedRange(photo) {
  const duration = trimDurationMs(photo);
  if (!duration) return { duration: null, start: 0, end: 0, active: false };
  const trim = photo && photo.trim;
  if (trim) {
    const start = Number(trim.start_ms);
    const end = Number(trim.end_ms);
    if (Number.isFinite(start) && Number.isFinite(end)
        && start >= 0 && end > start && end <= duration) {
      return { duration, start: Math.round(start), end: Math.round(end), active: true };
    }
  }
  return { duration, start: 0, end: duration, active: false };
}

function trimEstimatedSavedBytes(photoId) {
  const preview = state.trimPreview;
  if (preview && Array.isArray(preview.trim_candidates)) {
    const match = preview.trim_candidates.find((item) => Number(item.photo_id) === Number(photoId));
    if (match && Number.isFinite(Number(match.estimated_saved_bytes))) {
      return Number(match.estimated_saved_bytes);
    }
  }
  const saved = state.trimSavedById[photoId];
  return Number.isFinite(Number(saved)) ? Number(saved) : null;
}

function pendingTrimEntries() {
  const entries = [];
  for (const group of groups()) {
    for (const photo of group.photos) {
      if (!isVideoPhoto(photo) || !photo.trim) continue;
      const duration = trimDurationMs(photo);
      if (!duration) continue;
      const start = Number(photo.trim.start_ms);
      const end = Number(photo.trim.end_ms);
      if (!Number.isFinite(start) || !Number.isFinite(end)
          || !(start >= 0 && end > start && end <= duration)) continue;
      const marks = Array.isArray(photo.marks) ? photo.marks : [];
      const locked = marks.includes("lock");
      if (photo.decision === "drop" && !locked) continue;
      entries.push({
        photo_id: photo.id,
        cluster_id: group.id,
        path: photo.path,
        start_ms: Math.round(start),
        end_ms: Math.round(end),
        duration_ms: duration,
        locked,
        starred: marks.includes("star"),
        estimated_saved_bytes: trimEstimatedSavedBytes(photo.id),
      });
    }
  }
  return entries.sort((a, b) => a.photo_id - b.photo_id);
}

// ------------------------------------------------------------------ 加载与视图切换

function readHashRoute() {
  const hash = window.location.hash || "";
  const [pathPart, queryPart = ""] = hash.split("?");
  const view = HASH_TO_VIEW[pathPart.toLowerCase()] || null;
  const params = new URLSearchParams(queryPart);
  return { view, params };
}

function readHashView() {
  return readHashRoute().view;
}

function buildHashForView(view) {
  const base = VIEW_TO_HASH[view];
  if (!base) return "";
  if (view !== "grid") return base;
  const params = new URLSearchParams();
  if (state.albumDay) params.set("day", state.albumDay);
  if (state.albumFlag) params.set("flag", state.albumFlag);
  if (state.albumReason) params.set("reason", state.albumReason);
  if (state.albumMedia) params.set("media", state.albumMedia);
  if (state.onlyUnviewed) params.set("unviewed", "1");
  if (state.onlyUndone) params.set("undone", "1");
  if (state.onlyStarred) params.set("mark", "star");
  const qs = params.toString();
  return qs ? `${base}?${qs}` : base;
}

function applyAlbumParamsFromHash(params) {
  state.albumDay = params.get("day") || null;
  state.albumFlag = params.get("flag") || null;
  state.albumReason = params.get("reason") || null;
  state.albumMedia = params.get("media") || null;
  state.onlyUnviewed = params.get("unviewed") === "1";
  state.onlyUndone = params.get("undone") === "1";
  state.onlyStarred = params.get("mark") === "star";
  if (el("only-unviewed")) el("only-unviewed").checked = state.onlyUnviewed;
  if (el("only-undone")) el("only-undone").checked = state.onlyUndone;
  if (el("only-starred")) el("only-starred").checked = state.onlyStarred;
  renderAlbumFilterChips();
}

function openAlbumWithFilter(filter = {}) {
  state.albumDay = filter.day || null;
  state.albumFlag = filter.flag || null;
  state.albumReason = filter.reason || null;
  state.albumMedia = filter.media || null;
  state.onlyUnviewed = Boolean(filter.unviewed);
  state.onlyUndone = Boolean(filter.undone);
  state.onlyStarred = filter.mark === "star";
  if (el("only-unviewed")) el("only-unviewed").checked = state.onlyUnviewed;
  if (el("only-undone")) el("only-undone").checked = state.onlyUndone;
  if (el("only-starred")) el("only-starred").checked = state.onlyStarred;
  renderAlbumFilterChips();
  setActiveView("grid");
}

function renderAlbumFilterChips() {
  const box = el("album-active-filters");
  if (!box) return;
  box.textContent = "";
  const chips = [];
  const flagNames = { sharpness: "疑似糊片", highlight_clip: "高光过曝", shadow_clip: "暗部欠曝" };
  const reasonNames = { "near-duplicate": "近似重复", "visual-similar": "画面相似" };
  const mediaNames = { video: "仅看视频", photo: "仅看照片" };
  if (state.albumDay) {
    chips.push({
      label: state.albumDay === "no-time" ? "未记录日期" : `日期 ${state.albumDay}`,
      clear: () => { state.albumDay = null; },
    });
  }
  if (state.albumReason) {
    chips.push({
      label: reasonNames[state.albumReason] || state.albumReason,
      clear: () => { state.albumReason = null; },
    });
  }
  if (state.albumFlag) {
    chips.push({
      label: flagNames[state.albumFlag] || state.albumFlag,
      clear: () => { state.albumFlag = null; },
    });
  }
  if (state.albumMedia) {
    chips.push({
      label: mediaNames[state.albumMedia] || state.albumMedia,
      clear: () => { state.albumMedia = null; },
    });
  }
  box.hidden = chips.length === 0;
  for (const ch of chips) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "album-filter-chip";
    btn.textContent = `${ch.label} ×`;
    btn.addEventListener("click", () => {
      ch.clear();
      renderAlbumFilterChips();
      syncHashForView("grid", true);
      applyGridFilterChange();
    });
    box.appendChild(btn);
  }
}

function syncHashForView(view, replace = false) {
  const target = buildHashForView(view);
  if (!target) return;
  if (window.location.hash === target) return;
  try {
    if (replace) {
      window.history.replaceState(null, "", target);
    } else {
      window.history.pushState(null, "", target);
    }
  } catch {
    window.location.hash = target;
  }
}

function libraryVisitKey(session) {
  const folder = session && session.scan && session.scan.folder;
  return folder ? String(folder) : "__default__";
}

function hasVisitedLibrary(key) {
  try {
    const raw = window.localStorage.getItem(VISITED_LIBS_STORAGE_KEY);
    if (!raw) return false;
    const list = JSON.parse(raw);
    return Array.isArray(list) && list.includes(key);
  } catch {
    return false;
  }
}

function markLibraryVisited(key) {
  try {
    const raw = window.localStorage.getItem(VISITED_LIBS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    const list = Array.isArray(parsed) ? parsed.filter((x) => typeof x === "string") : [];
    if (!list.includes(key)) {
      list.push(key);
      if (list.length > 64) list.shift();
      window.localStorage.setItem(VISITED_LIBS_STORAGE_KEY, JSON.stringify(list));
    }
  } catch {
    // 禁用存储时静默回退
  }
}

function sessionHasPriorActivity(session) {
  if (!session) return false;
  if (session.progress && session.progress.decided > 0) return true;
  if (session.scan && session.scan.quarantined > 0) return true;
  const rev = session.review;
  if (rev) {
    if (Array.isArray(rev.viewed) && rev.viewed.length > 0) return true;
    if (rev.counts && rev.counts.done > 0) return true;
  }
  return false;
}

function resolveLandingView(session) {
  const fromHash = readHashView();
  if (fromHash) return fromHash;
  const total = session && session.progress ? Number(session.progress.total || 0) : 0;
  const key = libraryVisitKey(session);
  const visited = hasVisitedLibrary(key);
  const hasActivity = sessionHasPriorActivity(session);
  if (total > 0 && !visited && !hasActivity) {
    return "review";
  }
  return "overview";
}

async function refresh() {
  await viewWrites;
  const session = await api("/api/session");
  state.session = session;
  renderHeader();
  renderTimeline();
  renderSidebar();
  const firstLoad = !state.resumed;
  if (firstLoad) {
    state.resumed = true;
    const resume = state.session && state.session.resume;
    if (resume && reviewOf(resume.group_id) !== "done" && goToResume()) {
      showStatus(`已自动回到上次看的位置（第 ${state.focus.index + 1} 张）`);
    } else {
      const firstUnreviewed = groups().find((g) => reviewOf(g.id) !== "done");
      if (firstUnreviewed) {
        const idx = Math.max(0, firstUnreviewed.photos.findIndex((p) => !wasViewed(p.id)));
        state.focus = { groupId: firstUnreviewed.id, index: idx };
      } else {
        goToResume();
      }
    }
  }
  const list = activeList();
  if (!state.focus || !list.some((g) => g.id === state.focus.groupId)) {
    state.focus = list[0] ? { groupId: list[0].id, index: 0 } : null;
  }
  updateFocusRing(true);
  renderWorkbench();
  renderTrashView();
  if (firstLoad && state.activeView !== "launch") {
    const hashRoute = readHashRoute();
    if (hashRoute.view === "grid") applyAlbumParamsFromHash(hashRoute.params);
    const landing = resolveLandingView(session);
    markLibraryVisited(libraryVisitKey(session));
    setActiveView(landing, { replaceHash: true });
    return;
  }
  syncViewMode();
  if (state.activeView === "overview") loadOverview();
  if (firstLoad && state.activeView === "review" && focusedPhoto()) recordFocus();
}

function setActiveView(view, options = {}) {
  const prevView = state.activeView;
  if (view === "review") {
    if (prevView !== "review") {
      state.stripInitialized = false;
      state.pendingNav = null;
    }
    const list = reviewGroups();
    if (!state.focus || !list.some((g) => g.id === state.focus.groupId)) {
      const firstUnreviewed = list.find((g) => reviewOf(g.id) !== "done");
      const fallback = firstUnreviewed || list[0] || null;
      state.focus = fallback
        ? {
          groupId: fallback.id,
          index: Math.max(0, fallback.photos.findIndex((p) => !wasViewed(p.id))),
        }
        : null;
    }
  }
  state.activeView = view;
  if (!options.skipHash) {
    syncHashForView(view, Boolean(options.replaceHash));
  }
  if (view !== "review") {
    cancelDarkroomFilmstripPrefetch();
    resetZoomState();
    stopDarkroomMedia();
    stopCompareVideos();
  }
  if (view !== "grid") {
    cancelGridFilmstripPrefetch();
    pauseAllGridVideos();
  }
  if (view !== "library") state.listeningShortcut = null;

  // 先完成目标视图 DOM 更新，再切换显隐，避免旧列表/旧筛选闪帧
  if (view === "grid") {
    syncGridVideoPreviewUI();
    renderTimeline();
    renderSidebar();
    updateFocusRing();
  } else if (view === "trash") {
    renderTrashView();
  } else if (view === "library") {
    renderVideoSupportSettings();
    renderCacheInfo();
    syncShortcutUI();
  }

  syncViewMode();
  if (prevView !== view && view !== "review") {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }

  if (view === "overview") {
    loadOverview();
  } else if (view === "review") {
    renderWorkbench();
    recordDisplayedPhoto();
    recordFocus();
    el("workbench").focus({ preventScroll: true });
  } else if (view === "grid") {
    hydrateThumbs(el("grid-view"));
    syncStickyOffsets();
    updateActiveDay();
    scheduleInitialGridFilmstripPrefetch();
  } else if (view === "trash") {
    hydrateThumbs(el("trash-view"));
    loadQuarantineBatches();
    if (pendingTrimEntries().length > 0) loadTrimPreview();
  }
}

function setWorkbenchFilter(filter) {
  state.wbFilter = filter;
  state.wbSessionSeenGroupIds.clear();
  state.stripInitialized = false;
  state.pendingNav = null;
  const list = reviewGroups();
  if (!state.focus || !list.some((g) => g.id === state.focus.groupId)) {
    state.focus = list[0] ? { groupId: list[0].id, index: 0 } : null;
  }
  updateFocusRing();
  renderWorkbench();
  recordDisplayedPhoto();
  recordFocus();
}

function syncViewMode() {
  const view = state.activeView;
  const isLaunch = view === "launch";
  document.body.classList.toggle("launch-open", isLaunch);
  document.body.classList.toggle("wb-open", view === "review");
  el("app-rail").hidden = isLaunch;
  el("launch-view").hidden = !isLaunch;
  el("overview-view").hidden = view !== "overview";
  el("workbench").hidden = view !== "review";
  el("grid-view").hidden = view !== "grid";
  el("trash-view").hidden = view !== "trash";
  el("library-view").hidden = view !== "library";

  el("view-overview").setAttribute("aria-pressed", String(view === "overview"));
  el("view-review").setAttribute("aria-pressed", String(view === "review"));
  el("view-grid").setAttribute("aria-pressed", String(view === "grid"));
  el("nav-trash").setAttribute("aria-pressed", String(view === "trash"));
  el("nav-library").setAttribute("aria-pressed", String(view === "library"));

  if (view === "grid") {
    hydrateThumbs(el("grid-view"));
    syncStickyOffsets();
    updateActiveDay();
  } else {
    syncStickyOffsets();
  }
}

// ------------------------------------------------------------------ 启动引导页与切库

let stopLaunchProgress = null;

function ensureMatrixCells(container, count) {
  if (!container) return [];
  if (container.children.length !== count) {
    container.textContent = "";
    const frag = document.createDocumentFragment();
    for (let i = 0; i < count; i += 1) {
      const cell = document.createElement("span");
      cell.className = "m-cell";
      cell.style.setProperty("--i", String(i % 24));
      frag.appendChild(cell);
    }
    container.appendChild(frag);
  }
  return Array.from(container.children);
}

function paintMatrixProgress(matrixEl, detailEl, pctEl, data, fallbackText = "处理中…", cellCount = 96) {
  const cells = ensureMatrixCells(matrixEl, cellCount);
  const total = data && Number(data.total) > 0 ? Number(data.total) : 0;
  const done = data && Number(data.done) >= 0 ? Number(data.done) : 0;
  const stage = (data && data.stage) || "";

  if (stage === "group") {
    for (const c of cells) c.className = "m-cell is-cluster";
    if (detailEl) detailEl.textContent = (data && (data.message || data.stage_label)) || "正在智能分组…";
    if (pctEl) pctEl.textContent = "100%";
    return;
  }

  if (total > 0) {
    const ratio = Math.max(0, Math.min(1, done / total));
    const pct = data.percent != null
      ? Math.max(0, Math.min(100, Number(data.percent)))
      : Math.round(ratio * 100);
    const lit = Math.round(ratio * cells.length);
    const isScan = stage === "scan";
    for (let i = 0; i < cells.length; i += 1) {
      const c = cells[i];
      if (isScan) {
        c.className = i < lit ? "m-cell is-scanned" : i === lit && lit < cells.length ? "m-cell is-head" : "m-cell";
      } else {
        c.className = i < lit ? "m-cell is-good" : i === lit && lit < cells.length ? "m-cell is-head" : "m-cell is-scanned";
      }
    }
    const label = data.stage_label || data.message || fallbackText;
    if (detailEl) detailEl.textContent = `${label} ${done} / ${total}`;
    if (pctEl) pctEl.textContent = `${pct}%`;
  } else {
    for (const c of cells) c.className = "m-cell is-indeterminate";
    if (detailEl) detailEl.textContent = (data && (data.message || data.stage_label)) || fallbackText;
    if (pctEl) pctEl.textContent = "…";
  }
}

function startProgressPoller(onUpdate) {
  let stopped = false;
  let timer = null;
  const tick = async () => {
    if (stopped) return;
    try {
      const data = await api("/api/progress");
      if (!stopped && data) onUpdate(data);
    } catch {
      // 轮询失败静默重试
    }
    if (!stopped) timer = setTimeout(tick, 220);
  };
  tick();
  return () => {
    stopped = true;
    if (timer) clearTimeout(timer);
  };
}

function setLaunchError(message) {
  const node = el("launch-error");
  if (!node) return;
  node.textContent = message || "";
  node.hidden = !message;
}

function setLaunchStep(activeStep) {
  const steps = document.querySelectorAll("#launch-steps .launch-step");
  for (const step of steps) {
    const idx = Number(step.dataset.step);
    step.classList.toggle("is-done", idx < activeStep);
    step.classList.toggle("is-active", idx === activeStep);
  }
}

function resetIrisPortal() {
  const portal = el("iris-portal");
  if (!portal) return;
  portal.classList.remove("is-charging", "is-opening");
  portal.hidden = true;
}

function waitImageReady(img, timeoutMs = 160) {
  if (!img || !img.src || (img.complete && img.naturalWidth > 0)) {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(finish, timeoutMs);
    if (typeof img.decode === "function") {
      img.decode().then(finish, finish);
    } else {
      img.addEventListener("load", finish, { once: true });
      img.addEventListener("error", finish, { once: true });
    }
  });
}

function setLaunchBusy(busy, folder = "") {
  state.launchBusy = busy;
  el("launch-form-panel").hidden = busy;
  const panel = el("launch-progress-panel");
  panel.hidden = !busy;
  el("launch-view")?.classList.remove("is-exiting", "is-converging");
  if (stopLaunchProgress) {
    stopLaunchProgress();
    stopLaunchProgress = null;
  }
  const matrixEl = el("launch-matrix");
  const detailEl = el("launch-progress-detail");
  const pctEl = el("launch-progress-pct");
  if (busy) {
    el("launch-progress-folder").textContent = folder;
    setLaunchStep(0);
    paintMatrixProgress(matrixEl, detailEl, pctEl, null, "正在扫描照片…", 96);
    stopLaunchProgress = startProgressPoller((data) => {
      if (!data.active) return;
      if (data.stage === "scan") setLaunchStep(0);
      else if (data.stage === "rate" || data.stage === "embed") setLaunchStep(1);
      else if (data.stage === "group") setLaunchStep(2);
      paintMatrixProgress(matrixEl, detailEl, pctEl, data, "正在整理相册…", 96);
    });
  }
}

function formatRecentMeta(entry) {
  const parts = [];
  if (entry.total_clusters > 0) {
    parts.push(`已看 ${entry.reviewed_clusters}/${entry.total_clusters} 组`);
  } else if (entry.total_photos > 0) {
    parts.push(`共 ${entry.total_photos} 张`);
  }
  return parts;
}

function renderLaunchView() {
  const ws = state.workspace;
  el("launch-back").hidden = !state.workspaceLoaded;
  el("launch-pick-btn").hidden = !(ws && ws.can_pick_folder);
  const recentSection = el("launch-recent");
  const recentList = el("launch-recent-list");
  const recent = (ws && ws.recent) || [];
  recentSection.hidden = recent.length === 0;
  recentList.textContent = "";
  for (const entry of recent) {
    const li = document.createElement("li");
    li.className = "launch-recent-row";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "launch-recent-item";
    button.addEventListener("click", () => openWorkspace(entry.folder));

    const main = document.createElement("div");
    main.className = "launch-recent-main";
    const name = document.createElement("span");
    name.className = "launch-recent-name";
    name.textContent = entry.name || shortName(entry.folder);
    const path = document.createElement("span");
    path.className = "launch-recent-path";
    path.textContent = entry.folder;
    path.title = entry.folder;
    main.append(name, path);

    const meta = document.createElement("div");
    meta.className = "launch-recent-meta";
    const summaryParts = formatRecentMeta(entry);
    if (summaryParts.length) {
      const span = document.createElement("span");
      span.textContent = summaryParts.join(" · ");
      meta.append(span);
    }
    if (entry.dropped > 0) {
      const dropSpan = document.createElement("span");
      dropSpan.className = "is-drop";
      dropSpan.textContent = `待删 ${entry.dropped} 张`;
      meta.append(dropSpan);
    }

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "launch-recent-remove";
    removeBtn.textContent = "×";
    removeBtn.title = "仅从最近打开移除（不删原图）";
    removeBtn.setAttribute("aria-label", `从最近打开移除 ${entry.name || entry.folder}`);
    removeBtn.addEventListener("click", async (event) => {
      event.stopPropagation();
      try {
        const res = await api("/api/workspace/recent/remove", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder: entry.folder }),
        });
        if (state.workspace) state.workspace.recent = res.recent || [];
        renderLaunchView();
      } catch (err) {
        setLaunchError(err.message || "移除历史记录失败");
      }
    });

    button.append(main, meta);
    li.append(button, removeBtn);
    recentList.append(li);
  }
  syncShortcutUI();
}

async function fetchWorkspace() {
  try {
    const ws = await api("/api/workspace");
    state.workspace = ws;
    state.workspaceLoaded = Boolean(ws.loaded);
    document.body.dataset.loaded = state.workspaceLoaded ? "1" : "0";
    renderLaunchView();
    return ws;
  } catch {
    return null;
  }
}

async function openLaunchView() {
  setLaunchError("");
  showStatus("");
  resetIrisPortal();
  setLaunchBusy(false);
  setActiveView("launch");
  await fetchWorkspace();
  if (state.workspace && state.workspace.folder) {
    el("launch-folder-input").value = state.workspace.folder;
  }
}

async function pickFolder() {
  if (state.launchBusy) return;
  setLaunchError("");
  const btn = el("launch-pick-btn");
  btn.disabled = true;
  try {
    const result = await api("/api/workspace/pick-folder", { method: "POST" });
    if (result && !result.cancelled && result.folder) {
      el("launch-folder-input").value = result.folder;
      await openWorkspace(result.folder);
    }
  } catch (error) {
    setLaunchError(error.message || "无法打开系统文件夹选择器，请直接粘贴路径");
  } finally {
    btn.disabled = false;
  }
}

function sweepMatrixToComplete(matrixEl, detailEl, pctEl, durationMs = 550) {
  return new Promise((resolve) => {
    const start = performance.now();
    function step(now) {
      const t = Math.min(1, (now - start) / durationMs);
      // easeOutCubic：起步干脆、收尾丝滑
      const eased = 1 - Math.pow(1 - t, 3);
      const done = Math.round(eased * 96);
      if (t < 0.35) setLaunchStep(0);
      else if (t < 0.85) setLaunchStep(1);
      else setLaunchStep(2);
      paintMatrixProgress(
        matrixEl,
        detailEl,
        pctEl,
        {
          stage: "rate",
          stage_label: "已复用本地索引 · 快速载入",
          done,
          total: 96,
          percent: Math.round(eased * 100),
        },
        "已复用本地索引",
        96
      );
      if (t < 1) requestAnimationFrame(step);
      else resolve();
    }
    requestAnimationFrame(step);
  });
}

async function openWorkspace(folder) {
  const cleaned = (folder || "").trim();
  if (!cleaned) {
    setLaunchError("请先选择或粘贴照片文件夹路径");
    el("launch-folder-input").focus();
    return;
  }
  if (state.launchBusy) return;
  const startedAt = performance.now();
  setLaunchError("");
  setLaunchBusy(true, cleaned);
  try {
    await api("/api/workspace/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ folder: cleaned }),
    });
    if (stopLaunchProgress) {
      stopLaunchProgress();
      stopLaunchProgress = null;
    }
    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const transitionMode = loadLaunchTransition();
    const useIrisRelay = !reduced && transitionMode === "iris-relay";
    const elapsed = performance.now() - startedAt;
    if (!reduced && elapsed < 900) {
      await sweepMatrixToComplete(
        el("launch-matrix"),
        el("launch-progress-detail"),
        el("launch-progress-pct"),
        useIrisRelay ? 420 : 550
      );
    }
    setLaunchStep(3);
    paintMatrixProgress(
      el("launch-matrix"),
      el("launch-progress-detail"),
      el("launch-progress-pct"),
      { stage: "group", message: "整理完成，正在进入暗房…" },
      "整理完成",
      96
    );
    state.workspaceLoaded = true;
    document.body.dataset.loaded = "1";
    state.session = null;
    state.overview = null;
    state.overviewJson = null;
    state.resumed = false;
    state.focus = null;
    state.stripInitialized = false;
    state.pendingNav = null;
    state.wbFilter = "all";
    state.wbSessionSeenGroupIds = new Set();
    state.batch = null;
    state.batches = [];
    state.trimSavedById = {};
    state.trimPreview = null;
    state.doneDismissed = false;
    clusterEls.clear();
    dayEls.clear();
    queueEls.clear();
    pendingViews.clear();
    showStatus("");
    showBatchBar();
    await refresh();
    await initSearchIndexStatus();

    const wb = el("workbench");
    const rail = el("app-rail");
    if (useIrisRelay) {
      // 第 2 棒：清场收束 + 双环反向校准 + 极限“咔哒”锁紧 + 屏息真空（同时预解码主图）
      const portal = el("iris-portal");
      el("launch-view")?.classList.add("is-converging");
      if (portal) {
        portal.classList.remove("is-charging", "is-opening");
        portal.hidden = false;
        void portal.offsetWidth;
        portal.classList.add("is-charging");
      }
      await Promise.all([
        new Promise((r) => setTimeout(r, 740)),
        waitImageReady(el("wb-img-b"), 680),
      ]);

      // 第 3 & 4 棒：孔内透光 → 双重冲击波撕开黑幕 + 1.36x 镜头推进合焦 + 480ms 后工具栏入位
      const landing = resolveLandingView(state.session);
      markLibraryVisited(libraryVisitKey(state.session));
      setActiveView(landing, { replaceHash: true });
      record("session_start");
      setLaunchBusy(false);
      if (wb) {
        wb.classList.remove("is-entering", "is-iris-entering");
        void wb.offsetWidth;
        wb.classList.add("is-iris-entering");
      }
      if (rail) {
        rail.classList.remove("is-iris-entering");
        void rail.offsetWidth;
        rail.classList.add("is-iris-entering");
      }
      if (portal) {
        portal.classList.remove("is-charging");
        portal.classList.add("is-opening");
      }
      setTimeout(() => resetIrisPortal(), 960);
      setTimeout(() => {
        wb?.classList.remove("is-iris-entering");
        rail?.classList.remove("is-iris-entering");
      }, 1100);
      if (landing === "review") wb?.focus({ preventScroll: true });
    } else {
      // 保留方案 1（matrix）：引导页淡出 + 看片页显影入场
      if (!reduced) {
        el("launch-view")?.classList.add("is-exiting");
        await new Promise((r) => setTimeout(r, 260));
      }
      const landing = resolveLandingView(state.session);
      markLibraryVisited(libraryVisitKey(state.session));
      setActiveView(landing, { replaceHash: true });
      record("session_start");
      setLaunchBusy(false);
      if (wb && !reduced && landing === "review") {
        wb.classList.add("is-entering");
        setTimeout(() => wb.classList.remove("is-entering"), 560);
      }
      if (landing === "review") wb?.focus({ preventScroll: true });
    }
  } catch (error) {
    resetIrisPortal();
    setLaunchBusy(false);
    setLaunchError(error.message || "无法打开该文件夹，请检查路径是否存在");
    el("launch-folder-input").focus();
  }
}

function toggleShortcutModal(open) {
  const modal = el("shortcut-modal");
  if (!modal) return;
  const shouldOpen = open === undefined ? modal.hidden : Boolean(open);
  modal.hidden = !shouldOpen;
  if (shouldOpen) {
    syncShortcutUI();
    el("shortcut-modal-close").focus({ preventScroll: true });
  }
}

// ------------------------------------------------------------------ 全局状态与图库信息

function clusterReasonLabel(reason, size) {
  if (reason === "near-duplicate") return "相似图";
  if (reason === "visual-similar") return "画面相似";
  if (reason === "no-time") return "独照";
  return size >= 2 ? "连拍" : "独照";
}

function renderClusteringSettings() {
  const cfg = state.session && state.session.clustering;
  if (!cfg) return;
  const modeEl = el("cfg-group-mode");
  const modelEl = el("cfg-visual-model");
  const visThEl = el("cfg-visual-threshold");
  const phashEl = el("cfg-phash-threshold");
  const maxEl = el("cfg-max-group-size");
  const winEl = el("cfg-window-s");
  const noteEl = el("model-status-note");
  const embedBtn = el("btn-run-embed");
  if (!modeEl || !modelEl) return;

  modeEl.value = cfg.mode || "auto";
  visThEl.value = String(cfg.visual_threshold ?? 0.82);
  phashEl.value = String(cfg.phash_threshold ?? 8);
  maxEl.value = String(cfg.max_group_size ?? 24);
  winEl.value = String(cfg.window_s ?? 10);

  const models = Array.isArray(cfg.models) ? cfg.models : [];
  const modelFieldEl = el("cfg-visual-model-field");
  const dotEl = el("model-status-dot");
  const setupEl = el("model-setup-action");
  const prev = modelEl.value;
  modelEl.innerHTML = "";
  for (const m of models) {
    const opt = document.createElement("option");
    opt.value = m.kind;
    opt.textContent = m.label;
    modelEl.appendChild(opt);
  }
  const activeKind = cfg.visual_algo || prev || (models[0] && models[0].kind) || "dinov2-small/1";
  if ([...modelEl.options].some((o) => o.value === activeKind)) {
    modelEl.value = activeKind;
  }
  // 只有一个模型时不露出无意义的下拉框，未来扩展多模型时自动显示
  if (modelFieldEl) {
    modelFieldEl.hidden = models.length <= 1;
  }

  const chosen = models.find((m) => m.kind === modelEl.value) || models[0];
  const covered = (cfg.embedded_by_kind && cfg.embedded_by_kind[modelEl.value]) || 0;
  if (!chosen) {
    noteEl.textContent = "未检测到可用的画面识别模型。";
    if (dotEl) dotEl.classList.remove("is-ready");
    if (setupEl) setupEl.hidden = true;
    embedBtn.hidden = true;
    embedBtn.disabled = true;
  } else if (chosen.available) {
    noteEl.textContent =
      `本地画面识别已就绪（已分析 ${covered} / ${cfg.total_photos} 张）· 重新分组不影响已有标记`;
    if (dotEl) dotEl.classList.add("is-ready");
    if (setupEl) setupEl.hidden = true;
    embedBtn.hidden = false;
    embedBtn.disabled = false;
  } else {
    noteEl.textContent =
      "画面识别尚未就绪（当前按拍摄时间与相似图自动归组）· 点击右侧按钮即可本地离线启用";
    if (dotEl) dotEl.classList.remove("is-ready");
    if (setupEl) setupEl.hidden = false;
    embedBtn.hidden = true;
    embedBtn.disabled = true;
  }
}

async function setupVisionModel() {
  const btn = el("btn-setup-model");
  const fallbackEl = el("model-setup-fallback");
  const statusEl = el("clustering-status");
  const meterEl = el("clustering-progress-meter");
  const matrixEl = el("clustering-matrix");
  const detailEl = el("clustering-progress-detail");
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = "正在准备模型…";
  if (fallbackEl) fallbackEl.hidden = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在安装并下载本地模型（仅需一次，完成后完全离线可用），请稍候…";
  if (meterEl) {
    meterEl.hidden = false;
    paintMatrixProgress(matrixEl, detailEl, null, null, "正在准备本地画面识别环境…", 32);
  }
  const stopPoll = startProgressPoller((data) => {
    if (data.active) paintMatrixProgress(matrixEl, detailEl, null, data, "正在准备本地模型…", 32);
  });
  try {
    await api("/api/model/setup", { method: "POST" });
    await refresh();
    statusEl.textContent = "本地画面识别已就绪，可点击「分析画面特征」后重新分组。";
  } catch (err) {
    statusEl.textContent = `启用未完成：${err.message}。也可在终端运行右侧命令完成配置。`;
    if (fallbackEl) fallbackEl.hidden = false;
  } finally {
    stopPoll();
    if (meterEl) meterEl.hidden = true;
    btn.disabled = false;
    btn.textContent = "一键启用画面识别";
  }
}

function renderVideoSupportSettings() {
  const dotEl = el("video-status-dot");
  const noteEl = el("video-status-note");
  const setupEl = el("video-setup-action");
  const previewSelect = el("cfg-grid-video-preview");
  if (previewSelect) previewSelect.value = state.gridVideoPreview;
  if (!noteEl) return;
  const available = isVideoAvailable();
  if (available) {
    noteEl.textContent =
      "视频支持已就绪（封面抽帧与按需 H.264 兼容播放可用）· 兼容缓存保存在库目录 video_cache/";
    if (dotEl) dotEl.classList.add("is-ready");
    if (setupEl) setupEl.hidden = true;
  } else {
    noteEl.textContent =
      "视频支持尚未启用（视频仍可原生播放，但无封面抽帧与 HEVC 兼容转码）· 点击右侧按钮即可启用";
    if (dotEl) dotEl.classList.remove("is-ready");
    if (setupEl) setupEl.hidden = false;
  }
}

async function setupVideoSupport() {
  const btn = el("btn-setup-video");
  const fallbackEl = el("video-setup-fallback");
  const cmdEl = el("video-setup-cmd");
  const statusEl = el("video-setup-status");
  if (!btn || !statusEl) return;
  btn.disabled = true;
  btn.textContent = "正在启用视频支持…";
  if (fallbackEl) fallbackEl.hidden = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在安装视频支持组件（imageio-ffmpeg，仅需一次），请稍候…";
  try {
    const res = await api("/api/video/setup", { method: "POST" });
    if (res && res.ok === false) {
      const cmd = res.command || "uv sync --extra video";
      if (cmdEl) cmdEl.textContent = cmd;
      if (fallbackEl) fallbackEl.hidden = false;
      statusEl.textContent = `启用未完成：${res.error || "安装失败"}。也可在终端运行右侧命令完成配置。`;
    } else {
      await refresh();
      statusEl.textContent = "视频支持已就绪，封面抽帧与兼容播放现已可用。";
    }
  } catch (err) {
    if (cmdEl) cmdEl.textContent = "uv sync --extra video";
    if (fallbackEl) fallbackEl.hidden = false;
    statusEl.textContent = `启用未完成：${err.message}。也可在终端运行右侧命令完成配置。`;
  } finally {
    btn.disabled = false;
    btn.textContent = "一键启用视频支持";
  }
}

function getCacheInfo() {
  return (state.session && state.session.cache_info) || (state.workspace && state.workspace.cache_info) || null;
}

function renderCacheInfo() {
  const card = el("cache-info-card");
  if (!card) return;
  const info = getCacheInfo();
  const totalEl = el("cache-total-bytes");
  const thumbsEl = el("cache-thumbs-bytes");
  const videoEl = el("cache-video-bytes");
  const dbEl = el("cache-db-bytes");
  const pathEl = el("cache-dir-path");
  const revealBtn = el("btn-reveal-cache");
  if (!info) {
    if (totalEl) totalEl.textContent = "—";
    if (thumbsEl) thumbsEl.textContent = "—";
    if (videoEl) videoEl.textContent = "—";
    if (dbEl) dbEl.textContent = "—";
    if (pathEl) pathEl.textContent = "尚未加载图库";
    if (revealBtn) revealBtn.disabled = true;
    return;
  }
  if (totalEl) totalEl.textContent = formatBytes(info.total_bytes || 0);
  if (thumbsEl) thumbsEl.textContent = formatBytes(info.thumbs_bytes || 0);
  if (videoEl) videoEl.textContent = formatBytes(info.video_cache_bytes || 0);
  if (dbEl) dbEl.textContent = formatBytes(info.db_bytes || 0);
  if (pathEl) pathEl.textContent = info.cache_dir || "—";
  if (revealBtn) revealBtn.disabled = !info.cache_dir;
}

async function revealCacheDir() {
  const btn = el("btn-reveal-cache");
  const copyBtn = el("btn-copy-cache-dir");
  const statusEl = el("cache-reveal-status");
  if (!btn || !statusEl) return;
  btn.disabled = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在打开缓存目录…";
  try {
    const res = await api("/api/workspace/reveal-cache", { method: "POST" });
    if (res && res.ok === false) {
      if (copyBtn) copyBtn.hidden = false;
      statusEl.textContent = `无法自动打开缓存目录：${res.detail || "请手动前往该路径"}。`;
    } else {
      statusEl.textContent = "已在系统文件管理器中打开缓存目录。";
    }
  } catch (err) {
    if (copyBtn) copyBtn.hidden = false;
    statusEl.textContent = `无法自动打开缓存目录：${err.message}。可点击「复制路径」手动打开。`;
  } finally {
    const info = getCacheInfo();
    btn.disabled = !(info && info.cache_dir);
  }
}

async function applyGroupSettings() {
  const btn = el("btn-rebuild-group");
  const statusEl = el("clustering-status");
  const payload = {
    mode: el("cfg-group-mode").value,
    window_s: Math.max(0, parseInt(el("cfg-window-s").value, 10) || 0),
    phash_threshold: Math.max(0, parseInt(el("cfg-phash-threshold").value, 10) || 0),
    visual_threshold: Math.min(1, Math.max(0, parseFloat(el("cfg-visual-threshold").value) || 0.82)),
    max_group_size: Math.max(2, parseInt(el("cfg-max-group-size").value, 10) || 24),
    visual_model: el("cfg-visual-model").value || "dinov2-small/1",
  };
  btn.disabled = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在重新分组…";
  try {
    const res = await api("/api/group/rebuild", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.focus = null;
    state.stripInitialized = false;
    await refresh();
    const g = res.group;
    statusEl.textContent =
      `分组完成：共 ${g.clusters} 组（相似图 ${g.near_duplicate} 组，画面相似 ${g.visual_similar} 组），原有标记已全部保留。`;
  } catch (err) {
    statusEl.textContent = `重新分组失败：${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function saveDefaultConfig() {
  const btn = el("btn-save-default-config");
  const statusEl = el("clustering-status");
  const mode = el("cfg-group-mode").value;
  const payload = {
    default_mode: mode,
    time_window: Math.max(0, parseInt(el("cfg-window-s").value, 10) || 0),
    phash_threshold: Math.max(0, parseInt(el("cfg-phash-threshold").value, 10) || 0),
    visual_threshold: Math.min(1, Math.max(0, parseFloat(el("cfg-visual-threshold").value) || 0.82)),
    max_group_size: Math.max(2, parseInt(el("cfg-max-group-size").value, 10) || 24),
  };
  btn.disabled = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在保存默认配置…";
  try {
    await api("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    statusEl.textContent = "已设为默认配置，后续打开新相册将自动生效。";
  } catch (err) {
    statusEl.textContent = `保存默认配置失败：${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function triggerEmbed() {
  const btn = el("btn-run-embed");
  const statusEl = el("clustering-status");
  const meterEl = el("clustering-progress-meter");
  const matrixEl = el("clustering-matrix");
  const detailEl = el("clustering-progress-detail");
  const model = el("cfg-visual-model").value || "dinov2-small/1";
  btn.disabled = true;
  statusEl.hidden = false;
  statusEl.textContent = "正在本地分析画面特征，请稍候…";
  if (meterEl) {
    meterEl.hidden = false;
    paintMatrixProgress(matrixEl, detailEl, null, null, "正在分析画面特征…", 32);
  }
  const stopPoll = startProgressPoller((data) => {
    if (data.active) paintMatrixProgress(matrixEl, detailEl, null, data, "正在分析画面特征…", 32);
  });
  try {
    const res = await api("/api/embed", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    });
    const e = res.embed;
    await refresh();
    statusEl.textContent =
      `画面分析完成（共 ${e.photos} 张，新分析 ${e.computed} 张）。点击「应用并重新分组」立即生效。`;
  } catch (err) {
    statusEl.textContent = `画面分析失败：${err.message}`;
  } finally {
    stopPoll();
    if (meterEl) meterEl.hidden = true;
    renderClusteringSettings();
  }
}

function renderHeader() {
  renderProgress();
  const scan = state.session.scan;
  const note = el("scan-note");
  if (note) {
    if (!scan) {
      note.textContent = "尚未扫描当前目录";
    } else {
      const excluded = scan.excluded;
      const skippedText = scan.skipped ? `，跳过 ${scan.skipped} 个无法读取的文件` : "";
      const quarantinedText = scan.quarantined ? `，已移入隔离区 ${scan.quarantined} 张` : "";
      const missingText = scan.missing ? `，另有 ${scan.missing} 张原文件已移走（标记已保留）` : "";
      const otherCount = excluded.videos + excluded.png + excluded.raw + excluded.sidecars;
      note.textContent =
        `已索引 ${scan.photos} 张照片${skippedText}${quarantinedText}${missingText}` +
        (otherCount ? `（已忽略其他文件 ${otherCount} 个：视频 ${excluded.videos} / PNG ${excluded.png} / RAW ${excluded.raw}）` : "");
    }
  }
  const cfg = state.session.clustering;
  const modeNames = { auto: "智能融合", visual: "按画面相似", time: "仅按拍摄时间" };
  const windowNote = el("window-note");
  if (windowNote) {
    windowNote.textContent =
      state.session.window_s === null
        ? "尚未分组"
        : (cfg
          ? `${modeNames[cfg.mode] || cfg.mode} · 连拍 ${cfg.window_s} 秒内 · 每组最多 ${cfg.max_group_size} 张` +
            (state.calibrate ? `（pHash≤${cfg.phash_threshold} · 视觉≥${cfg.visual_threshold}）` : "")
          : "已自动分好组");
  }
  const lockedEl = el("locked-count");
  if (lockedEl) {
    lockedEl.textContent = `已保护 ${groups().reduce(
      (sum, g) => sum + g.photos.filter((p) => p.marks.includes("lock")).length, 0)} 张`;
  }
  renderClusteringSettings();
  renderVideoSupportSettings();
  renderCacheInfo();
  syncShortcutUI();
  renderTrashBadge();
  renderAgreement();
}

function syncShortcutUI() {
  const s = state.shortcuts;
  el("wb-drop").title = `标为不要 (${s.drop.toUpperCase()} / Delete)`;
  el("wb-lock").title = `保护不删 (${s.lock.toUpperCase()})`;
  el("wb-star").title = `喜欢 / 星标 (${s.star.toUpperCase()})`;
  for (const cap of document.querySelectorAll("kbd[data-keycap]")) {
    const kind = cap.dataset.keycap;
    if (s[kind]) cap.textContent = s[kind].toUpperCase();
  }
  for (const button of document.querySelectorAll("#shortcut-list .shortcut-key")) {
    const kind = button.dataset.shortcut;
    const listening = state.listeningShortcut === kind;
    button.classList.toggle("is-listening", listening);
    button.textContent = listening ? "请按按键…" : (s[kind] || "").toUpperCase();
  }
}

let hudTimer = null;
function showHud(text, tone = "muted") {
  const hud = el("wb-hud");
  const dot = el("wb-hud-dot");
  const label = el("wb-hud-text");
  if (!hud || !dot || !label) return;
  dot.className = `dot dot-${tone}`;
  label.textContent = text;
  hud.classList.add("is-visible");
  if (hudTimer) clearTimeout(hudTimer);
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  hudTimer = setTimeout(() => {
    hud.classList.remove("is-visible");
    hudTimer = null;
  }, reduced ? 400 : 600);
}

let groupAnchorTimer = null;
function showGroupAnchor(group, position, totalGroups) {
  const anchor = el("wb-group-anchor");
  if (!anchor || !group || position < 0) return;
  const reasonTag = clusterReasonLabel(group.reason, group.size);
  const timePart = group.started_at ? ` · ${group.started_at.slice(11, 19)}` : "";
  anchor.textContent = `第 ${position + 1} / ${totalGroups} 组 · ${reasonTag}${timePart} · ${group.size} 张`;
  anchor.classList.add("is-visible");
  if (groupAnchorTimer) clearTimeout(groupAnchorTimer);
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  groupAnchorTimer = setTimeout(() => {
    anchor.classList.remove("is-visible");
    groupAnchorTimer = null;
  }, reduced ? 450 : 750);
}

function renderProgress() {
  const review = state.session && state.session.review;
  const counts = (review && review.counts) || { done: 0, later: 0, stale: 0, total: 0 };
  const total = state.session ? state.session.progress.total : 0;
  const prog = el("progress");
  if (prog) prog.textContent = `共 ${total} 张 · ${counts.total} 组`;
  const meter = el("review-meter");
  if (meter) {
    meter.max = counts.total || 1;
    meter.value = counts.done;
  }
  renderDoneBar(counts);
  renderTrashBadge();
  if (state.activeView === "trash") renderTrashView();
}

// ------------------------------------------------------------------ 总览（数据成果看板）

const OV_RING_CIRCUMFERENCE = 2 * Math.PI * 50;

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n <= 0) return "0 MB";
  const kb = 1024;
  const mb = kb * 1024;
  const gb = mb * 1024;
  if (n >= gb) return `${(n / gb).toFixed(2)} GB`;
  if (n >= mb) return `${(n / mb).toFixed(1)} MB`;
  if (n >= kb) return `${Math.round(n / kb)} KB`;
  return `${n} B`;
}

async function loadOverview() {
  if (!state.workspaceLoaded) return;
  try {
    const data = await api("/api/overview");
    const serialized = JSON.stringify(data);
    if (state.overviewJson === serialized) return;
    state.overview = data;
    state.overviewJson = serialized;
    renderOverview(data);
  } catch (error) {
    showStatus(`无法读取总览统计：${error.message}`);
  }
}

function renderOverview(data) {
  if (!data || !data.core) return;
  const core = data.core;
  const p = core.photos || {};
  const b = core.bytes || {};
  const g = core.groups || {};
  const comp = core.companions || {};
  const facets = Array.isArray(data.facets) ? data.facets : [];

  const folderEl = el("ov-folder");
  if (folderEl) folderEl.textContent = core.folder || "";

  const goReviewBtn = el("ov-go-review");
  if (goReviewBtn) {
    goReviewBtn.textContent = g.remaining > 0 && g.done > 0
      ? `继续看片（剩 ${g.remaining} 组）`
      : g.done > 0 ? "回到看片" : "开始看片";
    goReviewBtn.hidden = (p.active || 0) === 0;
  }
  const pendingTrims = p.pending_trims || 0;
  const hasTrashEntry = (p.dropped || 0) > 0 || (p.quarantined || 0) > 0 || pendingTrims > 0;
  const goTrashBtn = el("ov-go-trash");
  if (goTrashBtn) {
    goTrashBtn.hidden = !hasTrashEntry;
    goTrashBtn.textContent = p.dropped > 0
      ? (pendingTrims > 0 ? `待删 / 裁剪清单 (${(p.dropped || 0) + pendingTrims})` : `待删清单 (${p.dropped})`)
      : pendingTrims > 0 ? `待裁剪视频 (${pendingTrims})` : "已隔离记录";
  }
  const openTrashBtn = el("ov-open-trash");
  if (openTrashBtn) openTrashBtn.hidden = !hasTrashEntry;

  const isEmpty = (p.total || 0) === 0;
  el("ov-empty").hidden = !isEmpty;
  el("ov-body").hidden = isEmpty;
  if (isEmpty) return;

  // 1. 成就 Hero 左：单一口径组复核进度环
  const groupPct = g.total > 0 ? Math.round((g.done / g.total) * 100) : 0;
  const offset = OV_RING_CIRCUMFERENCE * (1 - groupPct / 100);
  const arc = el("ov-ring-arc");
  if (arc) {
    arc.style.strokeDasharray = String(OV_RING_CIRCUMFERENCE.toFixed(2));
    arc.style.strokeDashoffset = String(offset.toFixed(2));
  }
  el("ov-ring-pct").textContent = `${groupPct}%`;
  el("ov-ring-headline").textContent = `${g.done} / ${g.total} 组`;
  el("ov-ring-sub").textContent = g.remaining > 0
    ? `还剩 ${g.remaining} 组待复核 · 共 ${p.total} 张照片`
    : `全部 ${g.total} 组已复核 · 共 ${p.total} 张照片`;

  // 2. 成就 Hero 右：预计可释放空间（诚实口径）
  const releasable = b.releasable || 0;
  const trimReleasable = b.trim_releasable || 0;
  const relPct = b.total > 0 ? Math.round((releasable / b.total) * 100) : 0;
  el("ov-releasable-bytes").textContent = formatBytes(releasable);
  const releasableBase = `待删 ${p.dropped} 张（${formatBytes(b.dropped)}）· 已移入隔离区 ${p.quarantined} 张（${formatBytes(b.quarantined)}）`;
  el("ov-releasable-sub").textContent = pendingTrims > 0
    ? `${releasableBase} · 待裁剪视频 ${pendingTrims} 条（${formatBytes(trimReleasable)}）· 占 ${relPct}%`
    : releasable > 0
      ? `${releasableBase} · 占 ${relPct}%`
      : "标为「不要」的照片会汇总到这里，移出前不触碰原片";
  el("ov-total-size").textContent = `${p.total} 张 · ${formatBytes(b.total)}`;

  const keepBytes = Math.max(0, (b.total || 0) - releasable);
  const denom = b.total || 1;
  el("ov-slim-keep").style.width = `${(keepBytes / denom) * 100}%`;
  el("ov-slim-drop").style.width = `${((b.dropped || 0) / denom) * 100}%`;
  el("ov-slim-trim").style.width = `${(trimReleasable / denom) * 100}%`;
  el("ov-slim-quarantined").style.width = `${((b.quarantined || 0) / denom) * 100}%`;

  // 3. 归组压缩漏斗
  const modeNames = { auto: "时间 + 画面", visual: "画面相似", time: "连拍时间" };
  el("ov-group-mode").textContent = g.mode ? (modeNames[g.mode] || g.mode) : "未分组";
  el("ov-compress-photos").textContent = String(p.active || 0);
  el("ov-compress-groups").textContent = String(g.total || 0);
  const reasons = g.by_reason || {};
  const parts = [];
  if (reasons["time-window"] > 0) parts.push(`连拍 ${reasons["time-window"]} 组`);
  if (reasons["near-duplicate"] > 0) parts.push(`近似重复 ${reasons["near-duplicate"]} 组`);
  if (g.visual_algo && reasons["visual-similar"] > 0) parts.push(`画面相似 ${reasons["visual-similar"]} 组`);
  el("ov-group-breakdown").textContent = g.multi > 0
    ? `含 ${g.multi} 个多张组（覆盖 ${g.multi_photos} 张：${parts.join(" · ")}）+ ${g.single} 张独立镜头`
    : `当前为 ${g.single} 张独立镜头`;

  const compRow = el("ov-companions-row");
  if ((comp.total || 0) > 0) {
    compRow.hidden = false;
    const cParts = [];
    if (comp["live-photo"]) cParts.push(`Live Photo ${comp["live-photo"]}`);
    if (comp["edit-record"]) cParts.push(`编辑记录 ${comp["edit-record"]}`);
    if (comp["edited-render"]) cParts.push(`修饰图 ${comp["edited-render"]}`);
    compRow.textContent = `已联动保护 ${comp.total} 个苹果伴生文件（${cParts.join(" · ")}），隔离与放回同步处理`;
  } else {
    compRow.hidden = true;
  }

  // 4. 严格互斥四分区去向条（之和严格等于 total）
  const segments = [
    { label: "已隔离", count: p.quarantined || 0, cls: "is-quarantined", onClick: () => setActiveView("trash") },
    { label: "待删", count: p.dropped || 0, cls: "is-drop", onClick: () => setActiveView("trash") },
    { label: "已看保留", count: p.kept_viewed || 0, cls: "is-keep", onClick: () => openAlbumWithFilter({}) },
    { label: "待看", count: p.unviewed || 0, cls: "is-unviewed", onClick: () => openAlbumWithFilter({ unviewed: true }) },
  ];
  const bar = el("ov-breakdown-bar");
  const legend = el("ov-breakdown-legend");
  bar.textContent = "";
  legend.textContent = "";
  el("ov-breakdown-summary").textContent = `共 ${p.total} 张`;
  for (const s of segments) {
    const share = p.total > 0 ? (s.count / p.total) * 100 : 0;
    if (s.count > 0) {
      const segEl = document.createElement("button");
      segEl.type = "button";
      segEl.className = `ov-stack-seg ${s.cls}`;
      segEl.style.width = `${Math.max(1.5, share)}%`;
      segEl.title = `${s.label}：${s.count} 张（${Math.round(share)}%）`;
      segEl.addEventListener("click", s.onClick);
      bar.appendChild(segEl);
    }
    const item = document.createElement("span");
    item.className = `ov-legend-item${s.count === 0 ? " is-zero" : ""}`;
    item.innerHTML = `<i class="ov-swatch ${s.cls}"></i><span>${s.label}</span><strong class="tabular">${s.count}</strong>`;
    legend.appendChild(item);
  }

  // 精选独立叠加角标（星标 / 保护）
  const picksRow = el("ov-picks-row");
  const starBtn = el("ov-pick-star");
  const lockSpan = el("ov-pick-lock");
  const hasStar = (p.starred || 0) > 0;
  const hasLock = (p.locked || 0) > 0;
  picksRow.hidden = !hasStar && !hasLock;
  starBtn.hidden = !hasStar;
  lockSpan.hidden = !hasLock;
  if (hasStar) el("ov-pick-star-val").textContent = `${p.starred} 张`;
  if (hasLock) el("ov-pick-lock-val").textContent = `${p.locked} 张`;

  // 5. 值得先看（动态 facets，有数据才出现）
  const facetsCard = el("ov-facets-card");
  const facetsGrid = el("ov-facets-grid");
  facetsGrid.textContent = "";
  facetsCard.hidden = facets.length === 0;
  for (const f of facets) {
    const isActionable = Boolean(f.filter);
    const node = document.createElement(isActionable ? "button" : "div");
    if (isActionable) node.type = "button";
    node.className = `ov-facet-card is-${f.kind}${isActionable ? "" : " is-static"}`;
    node.innerHTML =
      `<span class="ov-facet-label">${f.label}</span>` +
      `<strong class="ov-facet-count tabular">${f.count} <small>${f.unit || "张"}</small></strong>` +
      `<span class="ov-facet-action">${isActionable ? "去相册查看 →" : "可在图库重扫更新"}</span>`;
    if (isActionable) {
      node.addEventListener("click", () => openAlbumWithFilter(f.filter));
    }
    facetsGrid.appendChild(node);
  }

  // 6. 按天分布柱状图（每根柱可点击直达相册当天）+ 仅多设备时显示设备摘要
  const chart = el("ov-day-chart");
  chart.textContent = "";
  const days = core.by_day || [];
  if (days.length === 0) {
    chart.innerHTML = `<p class="ov-sub-stat">暂无日期分布数据</p>`;
  } else {
    const maxDay = Math.max(1, ...days.map((d) => d.total || 0));
    for (const d of days) {
      const removed = (d.dropped || 0) + (d.quarantined || 0);
      const totalH = Math.max(4, Math.round(((d.total || 0) / maxDay) * 100));
      const dropShare = d.total > 0 ? Math.round((removed / d.total) * 100) : 0;
      const col = document.createElement("button");
      col.type = "button";
      col.className = "ov-day-col";
      const shortLabel = d.day === "no-time" ? "无日期" : d.day.slice(5);
      col.title = `${d.day === "no-time" ? "未记录日期" : d.day}：共 ${d.total} 张` +
        (removed > 0 ? `（待删 ${d.dropped} · 已隔离 ${d.quarantined}）` : "") +
        " · 点击查看当天";
      col.innerHTML =
        `<span class="ov-day-count tabular">${d.total}</span>` +
        `<div class="ov-day-bar-wrap">` +
          `<div class="ov-day-bar" style="height:${totalH}%">` +
            `<div class="ov-day-drop" style="height:${dropShare}%"></div>` +
          `</div>` +
        `</div>` +
        `<span class="ov-day-label mono">${shortLabel}</span>`;
      col.addEventListener("click", () => openAlbumWithFilter({ day: d.day }));
      chart.appendChild(col);
    }
  }

  const metaFooter = el("ov-meta-footer");
  metaFooter.textContent = "";
  const devices = core.devices || [];
  if (devices.length > 1) {
    metaFooter.hidden = false;
    const grp = document.createElement("div");
    grp.className = "ov-meta-group";
    grp.innerHTML = `<span class="ov-meta-title">拍摄设备（${devices.length} 台）</span>`;
    for (const dev of devices) {
      const chip = document.createElement("span");
      chip.className = "ov-meta-chip";
      chip.textContent = `${dev.name} · ${dev.count}`;
      grp.appendChild(chip);
    }
    metaFooter.appendChild(grp);
  } else {
    metaFooter.hidden = true;
  }
}

function renderTrashBadge() {
  const count = droppedEntries().length + pendingTrimEntries().length;
  const badge = el("trash-badge");
  badge.textContent = String(count);
  badge.hidden = count === 0;
}

function renderDoneBar(counts) {
  const bar = el("done-bar");
  const finished = counts.total > 0 && counts.done >= counts.total;
  bar.hidden = !finished || state.doneDismissed || state.activeView === "trash";
  if (bar.hidden) return;
  const dropped = droppedEntries().length;
  el("done-text").textContent =
    `${counts.total} 组都看完了 · 已选出 ${dropped} 张不要` +
    (dropped ? " · 建议进待删清单最后确认一遍" : " · 全部保留");
  el("done-review").hidden = dropped === 0;
}

// ------------------------------------------------------------------ 待删清单（原侧栏+收尾二合一）

function renderTrashView() {
  const review = state.session && state.session.review;
  const counts = (review && review.counts) || { done: 0, later: 0, stale: 0, total: 0 };
  const total = state.session ? state.session.progress.total : 0;
  const entries = droppedEntries();
  const trimEntries = pendingTrimEntries();
  const remaining = Math.max(0, counts.total - counts.done);
  el("wrapup-progress").textContent =
    `已看完 ${counts.done}/${counts.total} 组` +
    (remaining > 0 ? `（还有 ${remaining} 组未看）` : "（全部已看完）") +
    ` · 留 ${total - entries.length} 张 / 不要 ${entries.length} 张`;
  el("wrapup-count").textContent = String(entries.length);
  el("wrapup-continue").textContent = remaining > 0
    ? `继续看未看的照片（还有 ${remaining} 组）`
    : "去相册";
  const resume = state.session && state.session.resume;
  el("wrapup-resume").hidden = !resume;
  el("wrapup-copy").disabled = entries.length === 0;
  const purgeBtn = el("wrapup-purge");
  purgeBtn.disabled = entries.length === 0 && trimEntries.length === 0;
  purgeBtn.textContent = trimEntries.length > 0
    ? (entries.length > 0 ? "清理待删并裁剪视频…" : `裁剪待处理视频 (${trimEntries.length})…`)
    : "移到隔离目录…";
  renderTrashCards(entries);
  renderTrashTrimSection(trimEntries);
  renderQuarantineBatches();
}

function renderTrashTrimSection(entries) {
  const section = el("wrapup-trim-section");
  const list = el("wrapup-trim-list");
  const summary = el("wrapup-trim-summary");
  if (!section || !list) return;
  if (!entries.length) {
    section.hidden = true;
    list.textContent = "";
    if (summary) summary.textContent = "";
    return;
  }
  section.hidden = false;
  list.textContent = "";
  const totalSaved = entries.reduce(
    (sum, entry) => sum + (Number.isFinite(Number(entry.estimated_saved_bytes))
      ? Number(entry.estimated_saved_bytes) : 0), 0
  );
  if (summary) {
    summary.textContent = `${entries.length} 条待裁剪`
      + (totalSaved > 0 ? ` · 预计释放 ${formatBytes(totalSaved)}` : "");
  }
  for (const entry of entries) {
    const item = document.createElement("li");
    item.className = "wrapup-trim-item";
    item.dataset.photo = String(entry.photo_id);
    const info = document.createElement("div");
    info.className = "wrapup-trim-info";
    const name = document.createElement("span");
    name.className = "wrapup-trim-name";
    name.textContent = shortName(entry.path);
    name.title = entry.path;
    const meta = document.createElement("span");
    meta.className = "wrapup-trim-meta";
    const saved = Number.isFinite(Number(entry.estimated_saved_bytes))
      ? ` · 预计释放 ${formatBytes(entry.estimated_saved_bytes)}`
      : "";
    meta.textContent = `保留 ${formatTrimClock(entry.start_ms)} – ${formatTrimClock(entry.end_ms)}`
      + saved + (entry.locked ? " · 已保护" : "");
    info.append(name, meta);
    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.className = "ghost-btn";
    clearBtn.textContent = "清除裁剪";
    clearBtn.addEventListener("click", () => clearTrimFromTrash(entry.photo_id));
    item.append(info, clearBtn);
    list.appendChild(item);
  }
}

async function loadTrimPreview() {
  try {
    const { preview } = await api("/api/quarantine/preview");
    state.trimPreview = preview;
    if (state.activeView === "trash") renderTrashTrimSection(pendingTrimEntries());
  } catch {
    // 待裁剪预览失败不阻塞待删清单展示
  }
}

async function clearTrimFromTrash(photoId) {
  const found = findPhotoEntryById(photoId);
  if (!found) return;
  const { photo } = found;
  try {
    await api(`/api/photos/${photoId}/trim`, { method: "DELETE" });
    photo.trim = null;
    delete state.trimSavedById[photoId];
    state.trimPreview = null;
    showStatus(`已清除 ${shortName(photo.path)} 的裁剪区间`);
    renderProgress();
    if (pendingTrimEntries().length > 0) await loadTrimPreview();
    else renderTrashView();
  } catch (error) {
    showRequestError(error);
  }
}

async function loadQuarantineBatches() {
  try {
    const data = await api("/api/quarantine/batches");
    state.batches = data.batches || [];
    if (state.activeView === "trash") renderQuarantineBatches();
  } catch (error) {
    showRequestError(error);
  }
}

function renderQuarantineBatches() {
  const section = el("quarantine-history");
  const list = el("quarantine-batches");
  const batches = state.batches || [];
  section.hidden = batches.length === 0;
  list.textContent = "";
  for (const batch of batches) {
    const row = document.createElement("li");
    row.className = "quarantine-batch";
    row.dataset.batch = String(batch.id);

    const head = document.createElement("div");
    head.className = "quarantine-batch-head";
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "quarantine-batch-meta";
    title.textContent = `批次 #${batch.id}（${batch.dir_name}）· 移出 ${batch.moved} 张`
      + (batch.active_count > 0 ? ` · 仍在隔离 ${batch.active_count} 张` : " · 已全部放回");
    const sub = document.createElement("div");
    sub.className = "quarantine-batch-sub";
    sub.textContent = `${formatTime(batch.created_at.slice(0, 19))}`
      + (batch.trash_root ? ` · ${batch.trash_root}` : "");
    info.append(title, sub);

    const restoreBatchBtn = document.createElement("button");
    restoreBatchBtn.type = "button";
    restoreBatchBtn.className = "ghost-btn";
    restoreBatchBtn.textContent = batch.active_count > 0 ? "全部放回" : "已全部放回";
    restoreBatchBtn.disabled = batch.active_count === 0;
    restoreBatchBtn.addEventListener("click", () => restoreQuarantine({ batch_id: batch.id }));
    head.append(info, restoreBatchBtn);
    row.append(head);

    if (batch.items && batch.items.length) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.className = "quarantine-batch-sub";
      summary.textContent = `查看 ${batch.items.length} 张明细`;
      const itemsList = document.createElement("ul");
      itemsList.className = "quarantine-items";
      for (const item of batch.items) {
        const li = document.createElement("li");
        li.className = "quarantine-item";
        const path = document.createElement("span");
        path.className = "path";
        path.textContent = item.original_path
          + (item.companion_count > 0 ? `（+${item.companion_count} 伴生）` : "");
        path.title = `${item.original_path} → ${item.quarantine_path}`;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ghost-btn";
        btn.textContent = item.restored_at ? "已放回" : "放回";
        btn.disabled = Boolean(item.restored_at);
        btn.addEventListener("click", () => restoreQuarantine({ photo_id: item.photo_id }));
        li.append(path, btn);
        itemsList.append(li);
      }
      details.append(summary, itemsList);
      row.append(details);
    }
    list.append(row);
  }
}

async function openPurgeModal() {
  showStatus("");
  try {
    const { preview } = await api("/api/quarantine/preview");
    state.trimPreview = preview;
    if (state.activeView === "trash") renderTrashTrimSection(pendingTrimEntries());
    const candidates = preview.candidates || [];
    const trimCandidates = preview.trim_candidates || [];
    const companionTotal = candidates.reduce(
      (sum, item) => sum + ((item.companions && item.companions.length) || 0),
      0
    );
    const extra = [];
    if (companionTotal > 0) extra.push(`连带 ${companionTotal} 个伴生文件`);
    if (preview.excluded_locked > 0) extra.push(`已保护跳过 ${preview.excluded_locked} 张`);
    if ((preview.skipped || []).length > 0) extra.push(`异常跳过 ${preview.skipped.length} 张`);
    if ((preview.trim_skipped || []).length > 0) extra.push(`裁剪跳过 ${preview.trim_skipped.length} 条`);
    const summaryParts = [`${preview.count || 0} 张照片`];
    if (trimCandidates.length > 0) {
      const trimBytes = preview.estimated_trim_saved_bytes || 0;
      summaryParts.push(`${trimCandidates.length} 条待裁剪视频（预计释放 ${formatBytes(trimBytes)}）`);
    }
    el("purge-modal-summary").textContent =
      `即将统一处理 ${summaryParts.join(" + ")}`
      + (extra.length ? `（${extra.join(" · ")}）` : "") + "。";

    const list = el("purge-modal-list");
    list.textContent = "";
    for (const item of candidates) {
      const li = document.createElement("li");
      li.className = "purge-modal-item is-drop";
      const type = document.createElement("span");
      type.className = "purge-modal-type";
      type.textContent = "待淘汰";
      const name = document.createElement("span");
      name.className = "purge-modal-name";
      const companionCount = (item.companions && item.companions.length) || 0;
      name.textContent = shortName(item.original_path)
        + (companionCount > 0 ? `（+${companionCount} 伴生）` : "");
      name.title = item.original_path;
      const meta = document.createElement("span");
      meta.className = "purge-modal-meta";
      meta.textContent = "整条移入隔离";
      li.append(type, name, meta);
      list.appendChild(li);
    }
    for (const item of trimCandidates) {
      const li = document.createElement("li");
      li.className = "purge-modal-item is-trim";
      const type = document.createElement("span");
      type.className = "purge-modal-type";
      type.textContent = "待裁剪视频";
      const name = document.createElement("span");
      name.className = "purge-modal-name";
      name.textContent = shortName(item.original_path);
      name.title = item.original_path;
      const meta = document.createElement("span");
      meta.className = "purge-modal-meta";
      meta.textContent = `${formatTrimClock(item.start_ms)} – ${formatTrimClock(item.end_ms)} · 释放 ${formatBytes(item.estimated_saved_bytes)}`;
      li.append(type, name, meta);
      list.appendChild(li);
    }
    list.hidden = candidates.length + trimCandidates.length === 0;
    const trimNote = el("purge-modal-trim-note");
    if (trimNote) trimNote.hidden = trimCandidates.length === 0;
    el("purge-modal-roots").textContent = preview.trash_roots.length
      ? `目标目录：${preview.trash_roots.join("；")}`
      : "当前没有可移出的照片。";
    el("purge-modal-confirm").disabled = (preview.count || 0) === 0 && trimCandidates.length === 0;
    el("purge-modal").hidden = false;
    el("purge-modal-cancel").focus({ preventScroll: true });
  } catch (error) {
    showRequestError(error);
  }
}

async function confirmPurge() {
  const btn = el("purge-modal-confirm");
  btn.disabled = true;
  try {
    const { purge } = await api("/api/quarantine/purge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    el("purge-modal").hidden = true;
    state.trimPreview = null;
    const movedCompanions = (purge.items || []).reduce(
      (sum, item) => sum + ((item.companions && item.companions.length) || 0),
      0
    );
    const companionNote = movedCompanions > 0 ? `（含 ${movedCompanions} 个伴生文件）` : "";
    const trimApplied = Array.isArray(purge.trim_applied) ? purge.trim_applied.length : 0;
    const trimSkipped = Array.isArray(purge.trim_skipped) ? purge.trim_skipped.length : 0;
    const moved = Number(purge.moved) || 0;
    const parts = [];
    if (moved > 0) parts.push(`已将 ${moved} 项${companionNote}移入隔离目录`);
    if (trimApplied > 0) parts.push(`完成 ${trimApplied} 条无损视频裁剪`);
    if (trimSkipped > 0) parts.push(`${trimSkipped} 条裁剪失败已跳过`);
    showStatus(
      parts.length
        ? `${parts.join("，")}，可随时从下方批次记录原路放回`
        : "没有照片或裁剪被处理"
    );
    await refresh();
    await loadQuarantineBatches();
  } catch (error) {
    showRequestError(error);
  } finally {
    btn.disabled = false;
  }
}

async function restoreQuarantine(payload) {
  showStatus("");
  try {
    const { restore } = await api("/api/quarantine/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showStatus(
      restore.skipped.length
        ? `已放回 ${restore.restored} 张，另有 ${restore.skipped.length} 张放回失败`
        : `已原路放回 ${restore.restored} 张照片（并自动恢复保留状态）`
    );
    await refresh();
    await loadQuarantineBatches();
  } catch (error) {
    showRequestError(error);
  }
}

function renderTrashCards(entries) {
  const list = el("wrapup-list");
  list.textContent = "";
  if (!entries.length) {
    const empty = document.createElement("li");
    empty.className = "path";
    empty.textContent = "还没有照片被标为「不要」";
    list.append(empty);
    return;
  }
  const holder = document.createElement("li");
  const cells = document.createElement("ul");
  cells.className = "wrapup-grid";
  for (const entry of entries) {
    const group = findGroup(entry.cluster_id);
    const photo = group && findPhoto(group, entry.photo_id);
    const cell = document.createElement("li");
    cell.className = "wrapup-card";
    const image = document.createElement("img");
    deferThumb(image, thumbUrl(entry.photo_id, GRID_SIZE), state.activeView === "trash");
    image.alt = shortName(entry.path);
    image.loading = "lazy";
    const meta = document.createElement("span");
    meta.className = "wrapup-card-meta";
    const position = group && photo ? group.photos.findIndex((p) => p.id === photo.id) + 1 : 0;
    meta.textContent = group
      ? `${formatTime(group.started_at).slice(5, 16)} · 第 ${position}/${group.size} 张`
      : shortName(entry.path);
    const name = document.createElement("span");
    name.className = "path";
    name.textContent = shortName(entry.path);
    name.title = entry.path;
    const undo = document.createElement("button");
    undo.type = "button";
    undo.textContent = "放回保留";
    undo.addEventListener("click", async () => {
      if (group && photo) await setPhotoDrop(group, photo, false);
    });
    cell.append(image, meta, name, undo);
    cells.append(cell);
  }
  holder.append(cells);
  list.append(holder);
}

function goToResume() {
  const resume = state.session && state.session.resume;
  const group = resume && findGroup(resume.group_id);
  if (!resume || !group) return false;
  const index = Math.max(0, group.photos.findIndex((photo) => photo.id === resume.photo_id));
  state.focus = { groupId: group.id, index };
  return true;
}

async function continueFromNextUnreviewed() {
  await viewWrites;
  const pending = groups().filter((group) => reviewOf(group.id) !== "done");
  const group = pending.find((entry) => entry.id === state.focus?.groupId)
    || pending.find((entry) => entry.id === state.session?.resume?.group_id) || pending[0];
  if (!group) {
    setActiveView("grid");
    return;
  }
  state.wbSessionSeenGroupIds.clear();
  for (const [key, id] of [
    ["onlyUnviewed", "only-unviewed"], ["onlyUndone", "only-undone"],
    ["onlyStarred", "only-starred"], ["onlyFlagged", "only-flagged"],
  ]) {
    if (state[key]) {
      el(id).checked = false;
      el(id).dispatchEvent(new Event("change"));
    }
  }
  openWorkbench(group, group.photos.findIndex((photo) => !wasViewed(photo.id)));
}

async function copyDroppedList() {
  const entries = droppedEntries();
  if (!entries.length) return;
  const text = entries.map((entry) => `${entry.photo_id}\t${entry.path}`).join("\n");
  try {
    await navigator.clipboard.writeText(text);
    el("wrapup-note").hidden = false;
    el("wrapup-note").textContent = `已复制 ${entries.length} 行（id \t 路径）到剪贴板`;
  } catch {
    el("wrapup-note").hidden = false;
    el("wrapup-note").textContent = "浏览器不允许写剪贴板；可用 cull report --format json 获取清单";
  }
}

// ------------------------------------------------------------------ 标定一致性

function renderAgreement() {
  el("calibrate-card").hidden = !CALIBRATE;
  el("only-flagged").closest("label").hidden = !CALIBRATE;
  const node = el("agreement");
  const note = el("agreement-note");
  node.hidden = !CALIBRATE || !state.diagnostic;
  note.hidden = !CALIBRATE || !state.diagnostic;
  if (!CALIBRATE || !state.diagnostic) return;
  const signals = state.session && state.session.signals;
  if (!signals) {
    node.textContent = "信号一致率：还没算过（先跑 cull rate）";
    return;
  }
  const parts = signals.agreement.map((entry) => {
    const label = (SIGNAL_LABELS[entry.signal] || {}).name || entry.signal;
    const rate = entry.rate === null ? "—" : `${Math.round(entry.rate * 100)}%`;
    return `${label} ${rate}`;
  });
  const orphaned = signals.counts.orphaned ? ` · 失效 ${signals.counts.orphaned}` : "";
  node.textContent = `一致率 ${parts.join("　")}${orphaned}`;
}

// ------------------------------------------------------------------ 已看追踪

function wasViewed(photoId) {
  return state.session?.review?.viewed?.includes(photoId) ?? false;
}

function markPhotoViewedById(photoId) {
  if (!photoId || state.activeView !== "review" || document.hidden ||
      wasViewed(photoId) || pendingViews.has(photoId)) return;
  pendingViews.add(photoId);
  viewWrites = viewWrites.then(async () => {
    try {
      const { review } = await api(`/api/photos/${photoId}/viewed`, {
        method: "PUT", keepalive: true,
      });
      const currentGroup = focusedGroup();
      if (state.activeView === "review" && state.wbFilter === "unreviewed" && currentGroup
          && reviewOf(currentGroup.id) !== "done"
          && review.statuses[String(currentGroup.id)] === "done") {
        state.wbSessionSeenGroupIds.add(currentGroup.id);
      }
      state.session.review = review;
      renderProgress();
      const group = focusedGroup();
      const current = focusedPhoto();
      if (state.activeView === "review" && group) {
        renderWorkbenchFilterBar();
        renderWorkbenchCounts(group);
        const list = reviewGroups();
        renderQueue(list, group);
        if (current) renderStrip(list, group, current);
      }
    } catch (error) {
      showRequestError(error);
    } finally {
      pendingViews.delete(photoId);
    }
  });
}

function recordDisplayedPhoto() {
  if (isCompareActive()) return;
  const image = el("wb-img-b");
  const video = el("wb-video");
  const photo = focusedPhoto();
  if (!photo || state.activeView !== "review" || document.hidden ||
      wasViewed(photo.id) || pendingViews.has(photo.id)) return;
  if (isVideoPhoto(photo)) {
    if (!video || video.dataset.photo !== String(photo.id)) return;
  } else {
    if (image.dataset.photo !== String(photo.id) || image.currentSrc !== image.src ||
        !image.complete || !image.naturalWidth) return;
  }
  markPhotoViewedById(photo.id);
}

function reviewOf(groupId) {
  return state.session?.review?.statuses[String(groupId)] || null;
}

// ------------------------------------------------------------------ 照片总览（网格）

const activeGridVideos = new Set();

function startGridVideoPreview(video, photoId) {
  if (!video || state.activeView !== "grid") return;
  video.muted = true;
  video.loop = true;
  const targetSrc = `/video/${photoId}`;
  if (video.dataset.src !== targetSrc) {
    video.dataset.src = targetSrc;
    video.src = targetSrc;
  }
  video.hidden = false;
  activeGridVideos.add(video);
  const p = video.play();
  if (p && typeof p.catch === "function") {
    p.catch(() => {
      // 浏览器策略或无法解码时回落封面图，不报错
      video.hidden = true;
      activeGridVideos.delete(video);
    });
  }
}

function stopGridVideoPreview(video) {
  if (!video) return;
  try {
    video.pause();
  } catch {
    // 忽略暂停异常
  }
  video.hidden = true;
  activeGridVideos.delete(video);
}

const gridVideoObserver = typeof IntersectionObserver !== "undefined"
  ? new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const card = entry.target;
        if (entry.isIntersecting && state.activeView === "grid") {
          scheduleGridFilmstripPrefetch([card.dataset.photo]);
        }
        const video = card.querySelector(".photo-video-preview");
        if (!video) continue;
        if (entry.isIntersecting && state.activeView === "grid" && state.gridVideoPreview === "viewport") {
          startGridVideoPreview(video, card.dataset.photo);
        } else {
          stopGridVideoPreview(video);
        }
      }
    },
    { threshold: 0.25 },
  )
  : null;

function pauseAllGridVideos() {
  for (const video of [...activeGridVideos]) {
    stopGridVideoPreview(video);
  }
  if (gridVideoObserver) gridVideoObserver.disconnect();
}

function syncGridVideoPreviewUI() {
  const mode = state.gridVideoPreview;
  const gridSelect = el("grid-video-preview-mode");
  const libSelect = el("cfg-grid-video-preview");
  if (gridSelect) gridSelect.value = mode;
  if (libSelect) libSelect.value = mode;
  pauseAllGridVideos();
  if (state.activeView === "grid" && gridVideoObserver) {
    for (const card of document.querySelectorAll("#timeline .photo.is-video")) {
      gridVideoObserver.observe(card);
    }
  }
}

function setGridVideoPreviewMode(mode) {
  state.gridVideoPreview = mode === "hover" ? "hover" : "viewport";
  saveGridVideoPreviewMode(state.gridVideoPreview);
  syncGridVideoPreviewUI();
}

function findPhotoEntryById(photoId) {
  const numId = Number(photoId);
  for (const group of groups()) {
    const idx = group.photos.findIndex((p) => p.id === numId);
    if (idx >= 0) return { group, photo: group.photos[idx], index: idx };
  }
  return null;
}

function matchesAlbumFilters(group, photo) {
  if (state.onlyUnviewed && reviewOf(group.id) === "done") return false;
  if (state.onlyUndone && group.decided >= group.size) return false;
  if (state.onlyStarred && !photo.marks.includes("star")) return false;
  if (state.onlyFlagged && (!Array.isArray(photo.signals) || photo.signals.length === 0)) return false;
  if (state.albumDay && groupDay(group) !== state.albumDay) return false;
  if (state.albumReason && !(group.reason === state.albumReason && group.size > 1)) return false;
  if (state.albumFlag && !(photo.signals || []).some((s) => s.signal === state.albumFlag)) return false;
  if (state.albumMedia && (photo.media_kind || "photo") !== state.albumMedia) return false;
  return true;
}

function renderSearchIndexStatus(status) {
  const box = el("search-index-status");
  const summary = el("search-index-summary");
  const toggle = el("search-index-toggle");
  const profileLabel = el("search-profile-label");
  const profileSelect = el("search-profile-select");
  if (!box || !summary || !toggle) return;
  state.searchIndexStatus = status || null;
  if (!status) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const stateName = String(status.state || "idle");
  const labels = { idle: "未建立", running: "索引中", paused: "已暂停", done: "已就绪", error: "异常" };
  const placesDone = Number(status.places_done || 0);
  const placesTotal = Number(status.places_total || 0);
  const photosIndexed = Number(status.photos_indexed || 0);
  const photosTotal = Number(status.photos_total || 0);
  const videosIndexed = Number(status.videos_indexed || 0);
  const videosTotal = Number(status.videos_total || 0);
  let text = `索引${labels[stateName] || stateName} · 地点 ${placesDone}/${placesTotal} · 照片 ${photosIndexed}/${photosTotal} · 视频 ${videosIndexed}/${videosTotal}`;
  if (status.vlm_available) {
    const captionsIndexed = Number(status.captions_indexed || 0);
    const captionsTotal = Number(status.captions_total || 0);
    text += ` · 理解 ${captionsIndexed}/${captionsTotal}`;
  }
  if (stateName === "error" && status.error) text += ` · ${status.error}`;
  summary.textContent = text;
  const profile = status.profile || null;
  if (profileLabel) {
    if (profile) {
      const backend = String(profile.backend || "onnx").toUpperCase();
      const effectiveTier = String(profile.effective_tier || "light");
      profileLabel.textContent = `${backend} · ${effectiveTier}`;
      profileLabel.title = String(profile.hardware_summary || "");
      profileLabel.hidden = false;
    } else {
      profileLabel.textContent = "";
      profileLabel.hidden = true;
    }
  }
  if (profileSelect) {
    if (profile) {
      profileSelect.value = String(profile.configured_tier || "auto");
      profileSelect.hidden = false;
      profileSelect.disabled = stateName === "running";
    } else {
      profileSelect.hidden = true;
    }
  }
  if (stateName === "running") {
    toggle.textContent = "暂停";
    toggle.dataset.action = "pause";
  } else if (stateName === "paused") {
    toggle.textContent = "继续";
    toggle.dataset.action = "start";
  } else {
    toggle.textContent = "开始索引";
    toggle.dataset.action = "start";
  }
  toggle.disabled = false;
}

async function fetchSearchIndexStatus() {
  try {
    const status = await api("/api/search/status");
    renderSearchIndexStatus(status);
    if (state.searchPendingRequery && status && status.state === "done") {
      state.searchPendingRequery = false;
      if (state.searchQuery) {
        await runAlbumSearch(state.searchQuery, { includeWeak: state.searchIncludeWeak });
      }
    }
    return status;
  } catch {
    return null;
  }
}

function startSearchIndexPolling() {
  if (state.searchIndexTimer) return;
  state.searchIndexTimer = window.setTimeout(async () => {
    state.searchIndexTimer = null;
    const status = await fetchSearchIndexStatus();
    if (status && status.state === "running") startSearchIndexPolling();
  }, 1200);
}

async function startSearchIndex() {
  try {
    const status = await api("/api/search/index", { method: "POST" });
    renderSearchIndexStatus(status);
    if (status && status.state === "running") startSearchIndexPolling();
    else await fetchSearchIndexStatus();
    return status;
  } catch (error) {
    const noteEl = el("album-search-note");
    if (noteEl) {
      noteEl.textContent = error.message || "索引启动失败";
      noteEl.hidden = false;
    }
    return null;
  }
}

async function pauseSearchIndex() {
  try {
    const status = await api("/api/search/index/pause", { method: "POST" });
    renderSearchIndexStatus(status);
  } catch {
    // 忽略暂停失败，状态条会在下次轮询中恢复
  }
}

async function updateSearchProfile(visionTier) {
  try {
    await api("/api/search/profile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ vision_tier: visionTier }),
    });
    await fetchSearchIndexStatus();
  } catch (error) {
    const noteEl = el("album-search-note");
    if (noteEl) {
      noteEl.textContent = error.message || "档位切换失败";
      noteEl.hidden = false;
    }
    await fetchSearchIndexStatus();
  }
}

async function initSearchIndexStatus() {
  if (!state.workspaceLoaded) {
    renderSearchIndexStatus(null);
    return;
  }
  const status = await fetchSearchIndexStatus();
  if (status && status.state === "running") startSearchIndexPolling();
}

function renderAlbumSearchMeta() {
  const clearBtn = el("album-search-clear");
  const badgesBox = el("album-search-badges");
  const noteEl = el("album-search-note");
  const input = el("album-search-input");
  const hasQuery = Boolean(state.searchQuery || (input && input.value.trim()));
  if (clearBtn) clearBtn.hidden = !hasQuery;
  if (!badgesBox || !noteEl) return;
  badgesBox.textContent = "";
  const data = state.searchResult;
  if (!data) {
    badgesBox.hidden = true;
    noteEl.hidden = true;
    noteEl.textContent = "";
    return;
  }
  const parsed = data.parsed || {};
  const badges = [];
  if (parsed.person_filter) badges.push(`人物: ${parsed.person_filter}`);
  if (parsed.place_filter) badges.push(`地点: ${parsed.place_filter}`);
  if (parsed.media_filter === "video") badges.push("媒体: 视频");
  else if (parsed.media_filter === "photo") badges.push("媒体: 照片");
  if (parsed.semantic_query) badges.push(`画面: ${parsed.semantic_query}`);
  for (const text of badges) {
    const span = document.createElement("span");
    span.className = "album-search-badge";
    span.textContent = text;
    badgesBox.append(span);
  }
  badgesBox.hidden = badges.length === 0;
  if (data.encoder_available === false && parsed.semantic_query) {
    noteEl.textContent =
      "尚未启用本地语义模型，当前仅支持地点与媒体筛选；可执行 cull model pull --model siglip2-b16-224/1 后建立语义索引。";
    noteEl.hidden = false;
  } else {
    noteEl.hidden = true;
    noteEl.textContent = "";
  }
}

async function runAlbumSearch(rawQuery, options = {}) {
  const q = String(rawQuery || "").trim();
  if (!q) {
    clearAlbumSearch();
    return;
  }
  state.searchQuery = q;
  state.searchBusy = true;
  const includeWeak = Boolean(options.includeWeak);
  state.searchIncludeWeak = includeWeak;
  renderAlbumSearchMeta();
  const params = new URLSearchParams();
  params.set("q", q);
  if (state.albumMedia) params.set("media", state.albumMedia);
  params.set("limit", "60");
  if (includeWeak) params.set("include_weak", "1");
  try {
    const data = await api(`/api/search?${params.toString()}`);
    if (state.searchQuery !== q) return;
    state.searchResult = data;
  } catch (error) {
    const noteEl = el("album-search-note");
    if (noteEl) {
      noteEl.textContent = error.message || "搜索失败";
      noteEl.hidden = false;
    }
    state.searchBusy = false;
    return;
  }
  state.searchBusy = false;
  renderAlbumSearchMeta();
  renderTimeline();
  renderSidebar();
  hydrateThumbs(el("grid-view"));
  syncStickyOffsets();
}

function clearAlbumSearch() {
  state.searchQuery = "";
  state.searchResult = null;
  state.searchBusy = false;
  state.searchIncludeWeak = false;
  state.searchPendingRequery = false;
  const input = el("album-search-input");
  if (input) input.value = "";
  renderAlbumSearchMeta();
  renderTimeline();
  renderSidebar();
  hydrateThumbs(el("grid-view"));
  syncStickyOffsets();
}

function renderTimeline() {
  pauseAllGridVideos();
  clusterEls.clear();
  dayEls.clear();
  const timeline = el("timeline");
  timeline.textContent = "";
  if (state.searchResult) {
    const result = state.searchResult;
    if (result.reason_code === "index_empty") {
      const card = document.createElement("section");
      card.className = "search-empty-card";
      card.id = "search-index-empty-card";
      const title = document.createElement("h2");
      title.textContent = "尚未建立画面语义索引";
      const desc = document.createElement("p");
      desc.textContent = "点击开始索引后，将在本地为照片与视频关键帧建立语义向量，全程离线。";
      const startBtn = document.createElement("button");
      startBtn.type = "button";
      startBtn.id = "search-index-start-btn";
      startBtn.className = "primary";
      startBtn.textContent = "开始索引";
      startBtn.addEventListener("click", async () => {
        startBtn.disabled = true;
        startBtn.textContent = "正在索引…";
        state.searchPendingRequery = true;
        await startSearchIndex();
      });
      card.append(title, desc, startBtn);
      timeline.append(card);
      return;
    }
    const items = Array.isArray(result.items) ? result.items : [];
    const matched = [];
    for (const item of items) {
      const found = findPhotoEntryById(item.photo_id);
      if (!found) continue;
      if (!matchesAlbumFilters(found.group, found.photo)) continue;
      matched.push({ ...found, item });
    }
    const filteredCount = Number(result.filtered_low_score_count || 0);
    const canShowWeak = filteredCount > 0 && !result.include_weak;
    if (!matched.length) {
      if (canShowWeak) {
        const wrap = document.createElement("div");
        wrap.className = "search-empty-filtered";
        const filteredNote = document.createElement("p");
        filteredNote.className = "empty";
        filteredNote.textContent = "匹配结果相关度过低，已全部过滤";
        const moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "ghost-btn search-weak-btn";
        moreBtn.textContent = `显示更多弱相关结果（${filteredCount}）`;
        moreBtn.addEventListener("click", () => {
          runAlbumSearch(state.searchQuery, { includeWeak: true });
        });
        wrap.append(filteredNote, moreBtn);
        timeline.append(wrap);
        return;
      }
      const empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "未找到匹配的照片或视频";
      timeline.append(empty);
      return;
    }
    const section = document.createElement("section");
    section.className = "day search-results-section";
    const heading = document.createElement("h2");
    heading.textContent = "搜索结果";
    const stat = document.createElement("span");
    stat.className = "day-stat";
    stat.textContent = `共 ${matched.length} 项`;
    heading.append(stat);
    section.append(heading);
    const grid = document.createElement("div");
    grid.className = "photos";
    for (const entry of matched) {
      const card = photoCard(entry.group, entry.photo, entry.index, {
        bestOffsetMs: entry.item.best_offset_ms,
      });
      renderSearchMatchMeta(entry.item, card.card);
      grid.append(card.card);
    }
    section.append(grid);
    if (canShowWeak) {
      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "ghost-btn search-weak-btn";
      moreBtn.textContent = `显示更多弱相关结果（${filteredCount}）`;
      moreBtn.addEventListener("click", () => {
        runAlbumSearch(state.searchQuery, { includeWeak: true });
      });
      section.append(moreBtn);
    }
    timeline.append(section);
    return;
  }
  const byDay = groupsByDay();
  if (!byDay.size) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent =
      state.onlyUnviewed || state.onlyUndone || state.onlyStarred || state.onlyFlagged ||
      state.albumDay || state.albumFlag || state.albumReason || state.albumMedia
        ? "没有符合筛选条件的照片组" : "库里还没有分组：先跑 cull group";
    timeline.append(empty);
    return;
  }
  for (const [day, list] of byDay) {
    const section = document.createElement("section");
    section.className = "day";
    section.id = `day-${day}`;
    const heading = document.createElement("h2");
    heading.textContent = dayLabel(day);
    const stat = document.createElement("span");
    stat.className = "day-stat";
    stat.textContent = dayStats(list);
    heading.append(stat);
    const unviewedInDay = list.filter((g) => reviewOf(g.id) !== "done");
    if (unviewedInDay.length > 0) {
      const markDay = document.createElement("button");
      markDay.type = "button";
      markDay.className = "day-mark-done ghost-btn";
      markDay.textContent = "当天标为已看";
      markDay.addEventListener("click", () => markDayDone(day, unviewedInDay));
      heading.append(markDay);
    }
    section.append(heading);
    for (const group of list) section.append(clusterBlock(group));
    timeline.append(section);
    dayEls.set(day, { section, link: null });
  }
}

function clusterBlock(group) {
  const root = document.createElement("article");
  root.className = group.size === 1 ? "cluster is-single" : "cluster";
  root.dataset.cluster = group.id;

  const head = document.createElement("header");
  head.className = "cluster-head";
  const time = document.createElement("span");
  time.className = "time";
  time.textContent = group.started_at ? group.started_at.slice(11, 19) : "未记录时间";
  const count = document.createElement("span");
  count.className = "count";
  count.textContent = group.size > 1 ? `连拍 ${group.size} 张` : "单张";
  head.append(time, count);

  if (CALIBRATE) {
    const meta = document.createElement("span");
    meta.className = "meta";
    const span = group.span_s === null ? "—" : `${group.span_s}s`;
    const gap = group.max_gap_s === null ? "—" : `${group.max_gap_s}s`;
    meta.textContent =
      `跨度 ${span} / 最大间隔 ${gap} / ${shortDevice(group.device_key)} / ${zoneLabel(group.offset)}`;
    meta.title = meta.textContent;
    head.append(meta);
    const feedbackLabels = [...group.feedback, ...group.feedback_stale];
    if (feedbackLabels.length) {
      const badge = document.createElement("span");
      badge.className = "cluster-feedback";
      badge.textContent = feedbackLabels.map((kind) => GROUP_FEEDBACK[kind]
        + (group.feedback_stale.includes(kind) ? "（已失效）" : "")).join(" · ");
      head.append(badge);
    }
  }

  const counter = document.createElement("span");
  counter.className = "counter";
  counter.textContent = `已标 ${group.decided}/${group.size}`;
  const isDone = reviewOf(group.id) === "done";
  const allViewed = group.photos.every((p) => wasViewed(p.id));
  const doneBtn = document.createElement("button");
  doneBtn.type = "button";
  doneBtn.className = "cluster-done-btn ghost-btn";
  doneBtn.textContent = isDone ? "已看 ✓" : "标为已看";
  doneBtn.setAttribute("aria-pressed", String(isDone));
  if (isDone && allViewed) {
    doneBtn.disabled = true;
    doneBtn.title = "组内照片已全部看过";
  } else {
    doneBtn.title = isDone ? "点击恢复为待看" : "将这组标为已看，从看片待看收件箱移出";
    doneBtn.addEventListener("click", () => toggleClusterDone(group, isDone));
  }
  const markAll = document.createElement("button");
  markAll.type = "button";
  markAll.textContent = group.size > 1 ? "整组不要" : "标不要";
  markAll.addEventListener("click", () => markWholeCluster(group));
  head.append(counter, doneBtn, markAll);

  const grid = document.createElement("div");
  grid.className = "photos";
  const photos = new Map();
  group.photos.forEach((photo, index) => {
    if (state.albumMedia && (photo.media_kind || "photo") !== state.albumMedia) return;
    const card = photoCard(group, photo, index);
    photos.set(photo.id, card);
    grid.append(card.card);
  });

  root.append(head, grid);
  clusterEls.set(group.id, { root, counter, photos });
  return root;
}

function renderPhotoCorners(container, photo) {
  container.textContent = "";
  if (photo.decision === "drop") {
    const pill = document.createElement("span");
    pill.className = "photo-corner-pill is-drop";
    pill.textContent = "不要";
    container.append(pill);
  }
  if (photo.marks.includes("lock")) {
    const pill = document.createElement("span");
    pill.className = "photo-corner-pill is-lock";
    pill.textContent = "保护";
    container.append(pill);
  }
  if (photo.marks.includes("star")) {
    const pill = document.createElement("span");
    pill.className = "photo-corner-pill is-star";
    pill.textContent = "★";
    container.append(pill);
  }
}

function renderSearchMatchMeta(item, card) {
  const summary = String(item.caption_summary || "").trim();
  const tags = Array.isArray(item.caption_tags)
    ? item.caption_tags.map((tag) => String(tag || "").trim()).filter(Boolean)
    : [];
  const sources = Array.isArray(item.match_sources)
    ? item.match_sources.map((source) => String(source || "").trim()).filter(Boolean)
    : [];
  const matchedObjects = Array.isArray(item.matched_objects)
    ? item.matched_objects.map((label) => String(label || "").trim()).filter(Boolean)
    : [];
  const persons = Array.isArray(item.persons)
    ? item.persons.map((name) => String(name || "").trim()).filter(Boolean)
    : [];
  if (!summary && !tags.length && !sources.length && !matchedObjects.length && !persons.length) return;
  const box = document.createElement("div");
  box.className = "photo-search-meta";
  const sourceLabels = { vector: "语义", fts: "文字", place: "地点", object: "物体", person: "人物" };
  for (const source of sources) {
    const chip = document.createElement("span");
    chip.className = "photo-search-source";
    chip.dataset.source = source;
    chip.textContent = sourceLabels[source] || source;
    box.append(chip);
  }
  if (summary) {
    const summaryEl = document.createElement("span");
    summaryEl.className = "photo-search-summary";
    summaryEl.textContent = summary;
    summaryEl.title = summary;
    box.append(summaryEl);
  }
  for (const tag of tags) {
    const tagEl = document.createElement("span");
    tagEl.className = "photo-search-tag";
    tagEl.textContent = `#${tag}`;
    box.append(tagEl);
  }
  for (const label of matchedObjects) {
    const objEl = document.createElement("span");
    objEl.className = "photo-search-tag photo-search-object";
    objEl.textContent = `物体: ${label}`;
    box.append(objEl);
  }
  for (const name of persons) {
    const personEl = document.createElement("span");
    personEl.className = "photo-search-tag photo-search-person";
    personEl.textContent = `人物: ${name}`;
    box.append(personEl);
  }
  card.append(box);
}

function photoCard(group, photo, index, opts = {}) {
  const isVideo = isVideoPhoto(photo);
  const card = document.createElement("figure");
  card.className = isVideo ? "photo is-video" : "photo";
  card.dataset.photo = photo.id;
  if (isVideo) card.dataset.mediaKind = "video";
  if (photo.decision === "drop") card.classList.add("dropped");

  const image = document.createElement("img");
  deferThumb(image, thumbUrl(photo.id, GRID_SIZE), state.activeView === "grid");
  image.alt = "";
  image.loading = "lazy";
  const open = document.createElement("button");
  open.className = "photo-open";
  open.type = "button";
  open.setAttribute("aria-label", `${isVideo ? "查看视频" : "查看照片"} ${shortName(photo.path)}`);
  open.append(image);
  const seekMs = isVideo && opts.bestOffsetMs !== null && opts.bestOffsetMs !== undefined
    ? Number(opts.bestOffsetMs)
    : null;
  open.addEventListener("click", () => {
    state.pendingSeekMs = seekMs !== null && Number.isFinite(seekMs) && seekMs >= 0 ? seekMs : null;
    openWorkbench(group, index);
  });

  if (isVideo) {
    const placeholder = document.createElement("span");
    placeholder.className = "photo-video-placeholder";
    placeholder.hidden = true;
    placeholder.innerHTML =
      `<svg aria-hidden="true"><use href="#icon-film"/></svg>` +
      `<span>${videoExtLabel(photo.path)}</span>`;
    image.addEventListener("error", () => {
      image.hidden = true;
      placeholder.hidden = false;
    });

    const preview = document.createElement("video");
    preview.className = "photo-video-preview";
    preview.muted = true;
    preview.loop = true;
    preview.playsInline = true;
    preview.preload = "none";
    preview.hidden = true;
    preview.addEventListener("error", () => {
      stopGridVideoPreview(preview);
    });
    open.append(placeholder, preview);

    const badge = document.createElement("span");
    badge.className = "photo-video-badge";
    const dur = formatDuration(photo.duration_ms);
    badge.textContent = dur ? `▶ ${dur}` : "▶ 视频";
    card.append(badge);
    if (seekMs !== null) {
      const seekBadge = document.createElement("span");
      seekBadge.className = "photo-seek-badge tabular";
      seekBadge.textContent = formatSeekOffset(seekMs);
      seekBadge.title = `最佳匹配时刻 ${formatSeekOffset(seekMs)}`;
      card.append(seekBadge);
    }

    let hoverTimer = null;
    card.addEventListener("mouseenter", () => {
      if (state.gridVideoPreview !== "hover" || state.activeView !== "grid") return;
      if (hoverTimer) window.clearTimeout(hoverTimer);
      hoverTimer = window.setTimeout(() => {
        hoverTimer = null;
        startGridVideoPreview(preview, photo.id);
      }, 120);
    });
    card.addEventListener("mouseleave", () => {
      if (hoverTimer) {
        window.clearTimeout(hoverTimer);
        hoverTimer = null;
      }
      if (state.gridVideoPreview === "hover") {
        stopGridVideoPreview(preview);
      }
    });
    if (gridVideoObserver && state.activeView === "grid") {
      gridVideoObserver.observe(card);
    }
  }

  const corners = document.createElement("div");
  corners.className = "photo-corners";
  renderPhotoCorners(corners, photo);

  const label = document.createElement("label");
  label.className = "photo-drop-toggle";
  const box = document.createElement("input");
  box.type = "checkbox";
  box.checked = photo.decision === "drop";
  box.addEventListener("change", () => {
    setFocus(group, index);
    setPhotoDrop(group, photo, box.checked);
  });
  const dropText = document.createElement("span");
  dropText.textContent = "不要";
  label.append(box, dropText);

  const markButtons = document.createElement("div");
  markButtons.className = "photo-marks";
  const lockBtn = document.createElement("button");
  lockBtn.type = "button";
  lockBtn.dataset.kind = "lock";
  lockBtn.setAttribute("aria-label", "保护");
  lockBtn.title = `保护不删 (${state.shortcuts.lock.toUpperCase()})`;
  lockBtn.setAttribute("aria-pressed", String(photo.marks.includes("lock")));
  lockBtn.innerHTML = `<svg aria-hidden="true"><use href="#icon-lock"/></svg>`;
  lockBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    setFocus(group, index);
    togglePhotoMark(photo, "lock", group);
  });
  markButtons.append(lockBtn);

  const actions = document.createElement("div");
  actions.className = "photo-actions";
  actions.append(label, markButtons);
  card.append(open, corners, actions);
  card.addEventListener("click", (event) => {
    if (label.contains(event.target) || open.contains(event.target)) return;
    setFocus(group, index);
  });
  return { card, box, corners };
}

// ------------------------------------------------------------------ M3 快速对比模式

const predecodedUrls = new Set();

function hasDefectSignal(photo) {
  return Array.isArray(photo?.signals) && photo.signals.length > 0;
}

function sortedGroupPhotos(group) {
  if (!group || !Array.isArray(group.photos)) return [];
  if (state.compareSort !== "sharpness") return [...group.photos];
  return [...group.photos].sort((a, b) => {
    const aVideo = isVideoPhoto(a);
    const bVideo = isVideoPhoto(b);
    if (aVideo !== bVideo) return aVideo ? 1 : -1;
    if (aVideo && bVideo) return 0;

    const aFlagged = hasDefectSignal(a);
    const bFlagged = hasDefectSignal(b);
    if (aFlagged !== bFlagged) return aFlagged ? 1 : -1;

    const aSharp = typeof a.sharpness === "number" && Number.isFinite(a.sharpness) ? a.sharpness : null;
    const bSharp = typeof b.sharpness === "number" && Number.isFinite(b.sharpness) ? b.sharpness : null;
    if (aSharp !== null && bSharp !== null && aSharp !== bSharp) return bSharp - aSharp;
    if (aSharp !== null && bSharp === null) return -1;
    if (aSharp === null && bSharp !== null) return 1;
    return 0;
  });
}

function activeGroupPhotos(group) {
  return sortedGroupPhotos(group).filter((p) => p.decision !== "drop");
}

function effectiveCompareCount(group) {
  if (!group || group.size <= 1) return 1;
  const active = activeGroupPhotos(group);
  if (active.length === 0) return 1;
  if (state.compareLayoutPref === 1) return 1;
  if (state.compareLayoutPref === 2) return 2;
  if (state.compareLayoutPref === 4) return 4;
  if (state.compareGroupId === group.id && state.compareGroupLayout !== null) {
    return state.compareGroupLayout;
  }
  if (active.length <= 1) return 1;
  return active.length >= 3 ? 4 : 2;
}

function isCompareActive(group = focusedGroup()) {
  return state.activeView === "review" && Boolean(group) && effectiveCompareCount(group) > 1;
}

function stopCompareVideos() {
  const grid = el("wb-compare-grid");
  if (!grid) return;
  for (const video of grid.querySelectorAll("video")) {
    try {
      video.pause();
    } catch {
      // 忽略暂停异常
    }
  }
}

function syncComparePool(group, { forceRebuild = false, preferPhotoId = null } = {}) {
  if (!group) {
    state.compareGroupId = null;
    state.compareGroupLayout = null;
    state.compareSlots = [];
    state.compareFocusedSlot = 0;
    return 1;
  }
  const active = activeGroupPhotos(group);
  const activeIds = active.map((p) => p.id);
  const activeSet = new Set(activeIds);
  const groupChanged = state.compareGroupId !== group.id;
  if (groupChanged) {
    resetZoomState();
    state.compareManualSwapId = null;
    state.compareGroupLayout = activeIds.length >= 3 ? 4 : activeIds.length === 2 ? 2 : null;
  }
  const targetCount = effectiveCompareCount(group);
  if (targetCount <= 1) {
    state.compareGroupId = group.id;
    state.compareSlots = [];
    state.compareFocusedSlot = 0;
    return 1;
  }

  if (groupChanged || forceRebuild || state.compareSlots.length === 0) {
    const slots = activeIds.slice(0, targetCount);
    while (slots.length < targetCount) slots.push(null);
    if (preferPhotoId != null && activeSet.has(preferPhotoId)) {
      const existing = slots.indexOf(preferPhotoId);
      if (existing >= 0) {
        state.compareFocusedSlot = existing;
      } else {
        const replaceIdx = Math.max(0, slots.findLastIndex((x) => x !== null));
        slots[replaceIdx] = preferPhotoId;
        state.compareFocusedSlot = replaceIdx;
      }
    } else {
      state.compareFocusedSlot = Math.max(0, slots.findIndex((x) => x !== null));
    }
    state.compareSlots = slots;
    state.compareGroupId = group.id;
  } else {
    const next = [...state.compareSlots];
    // 保持槽位空间稳定：已淘汰槽位优先就地补入下一张未展示照片；无余图时置 null 保留暗色占位格
    for (let i = 0; i < next.length; i++) {
      const id = next[i];
      if (id !== null && !activeSet.has(id) && id !== state.compareManualSwapId) {
        const replacement = activeIds.find((cand) => !next.includes(cand));
        next[i] = replacement !== undefined ? replacement : null;
      }
    }
    // 补满已空槽位（例如撤回恢复或扩容时）
    for (let i = 0; i < next.length; i++) {
      if (next[i] === null) {
        const extra = activeIds.find((cand) => !next.includes(cand));
        if (extra !== undefined) next[i] = extra;
      }
    }
    while (next.length < targetCount) {
      const extra = activeIds.find((cand) => !next.includes(cand));
      next.push(extra !== undefined ? extra : null);
    }
    let finalSlots = next;
    if (finalSlots.length > targetCount) {
      const focusedId = finalSlots[state.compareFocusedSlot];
      const nonNull = finalSlots.filter((id) => id !== null);
      finalSlots = nonNull.slice(0, targetCount);
      if (focusedId != null && !finalSlots.includes(focusedId) && finalSlots.length > 0) {
        finalSlots[finalSlots.length - 1] = focusedId;
        state.compareFocusedSlot = finalSlots.length - 1;
      }
      while (finalSlots.length < targetCount) finalSlots.push(null);
    }
    state.compareSlots = finalSlots;
    if (
      state.compareFocusedSlot < 0 ||
      state.compareFocusedSlot >= finalSlots.length ||
      finalSlots[state.compareFocusedSlot] === null
    ) {
      const firstValid = finalSlots.findIndex((id) => id !== null);
      state.compareFocusedSlot = firstValid >= 0 ? firstValid : 0;
    }
  }

  const focusedId = state.compareSlots[state.compareFocusedSlot];
  if (focusedId != null) {
    const origIdx = group.photos.findIndex((p) => p.id === focusedId);
    if (origIdx >= 0) {
      state.focus = { groupId: group.id, index: origIdx };
    }
  }
  return targetCount;
}

function resetZoomState() {
  state.zoomScale = ZOOM_MIN;
  state.zoom = false;
  state.zoomPan = { x: 0, y: 0 };
  state.compareSlotOffsets.clear();
  const pill = el("wb-zoom-pill");
  if (pill) pill.hidden = true;
}

function zoomMaxTranslate(container, img, scale) {
  const s = Math.max(ZOOM_MIN, scale);
  const baseW = (img && img.offsetWidth) || (container && container.clientWidth) || 1;
  const baseH = (img && img.offsetHeight) || (container && container.clientHeight) || 1;
  return {
    maxTx: Math.max(0, (baseW * (s - 1)) / 2),
    maxTy: Math.max(0, (baseH * (s - 1)) / 2),
  };
}

function clampNum(val, min, max) {
  return Math.max(min, Math.min(max, val));
}

function applyZoomTransforms() {
  const wasZoom = state.zoom;
  const zoomed = state.zoomScale > 1.001;
  state.zoom = zoomed;
  if (!zoomed) {
    state.zoomScale = ZOOM_MIN;
    state.zoomPan = { x: 0, y: 0 };
    state.compareSlotOffsets.clear();
  }
  const s = state.zoomScale;
  const fitBtn = el("wb-fit");
  const zoomBtn = el("wb-100");
  if (fitBtn) fitBtn.setAttribute("aria-pressed", String(!zoomed));
  if (zoomBtn) zoomBtn.setAttribute("aria-pressed", String(zoomed));

  const inCompare = isCompareActive();
  const pill = el("wb-zoom-pill");
  if (pill) {
    if (zoomed && state.activeView === "review") {
      pill.textContent = inCompare
        ? `${s.toFixed(1)}× · 拖动同步平移 · Shift 微调单格 · Esc 还原`
        : `${s.toFixed(1)}× · 拖动平移 · Esc 还原`;
      pill.hidden = false;
    } else {
      pill.hidden = true;
    }
  }

  if (inCompare) {
    const grid = el("wb-compare-grid");
    if (!grid || grid.hidden) return;
    for (const slot of grid.querySelectorAll(".compare-slot")) {
      const media = slot.querySelector(".compare-slot-media");
      const img = slot.querySelector(".compare-slot-img");
      if (!media || !img) continue;
      const slotIdx = Number(media.dataset.slot || 0);
      const photoId = slot.dataset.photo;
      media.classList.toggle("is-zoomed", zoomed);
      if (zoomed) {
        if (photoId && img.dataset.fullLoaded !== "1") {
          img.dataset.fullLoaded = "1";
          img.src = `/full/${photoId}`;
        }
        const { maxTx, maxTy } = zoomMaxTranslate(media, img, s);
        const offset = state.compareSlotOffsets.get(slotIdx) || { dx: 0, dy: 0 };
        const tx = clampNum(state.zoomPan.x * maxTx + offset.dx, -maxTx, maxTx);
        const ty = clampNum(state.zoomPan.y * maxTy + offset.dy, -maxTy, maxTy);
        img.style.transform = `translate3d(${tx.toFixed(1)}px, ${ty.toFixed(1)}px, 0) scale(${s.toFixed(4)})`;
        img.dataset.scale = s.toFixed(2);
        img.dataset.tx = tx.toFixed(1);
        img.dataset.ty = ty.toFixed(1);
      } else {
        img.style.transform = "";
        img.dataset.scale = "1.00";
        img.dataset.tx = "0.0";
        img.dataset.ty = "0.0";
      }
    }
    return;
  }

  const image = el("wb-img-b");
  const frame = el("wb-frame");
  const photo = focusedPhoto();
  if (!image || !frame || !photo || isVideoPhoto(photo)) return;
  image.classList.toggle("is-zoomed", zoomed);
  frame.classList.toggle("is-zoomed", zoomed);
  if (zoomed) {
    if (image.dataset.zoom !== "true") {
      image.dataset.zoom = "true";
      image.src = `/full/${photo.id}`;
    }
    const { maxTx, maxTy } = zoomMaxTranslate(frame, image, s);
    const tx = clampNum(state.zoomPan.x * maxTx, -maxTx, maxTx);
    const ty = clampNum(state.zoomPan.y * maxTy, -maxTy, maxTy);
    image.style.transform = `translate3d(${tx.toFixed(1)}px, ${ty.toFixed(1)}px, 0) scale(${s.toFixed(4)})`;
    image.dataset.scale = s.toFixed(2);
    image.dataset.tx = tx.toFixed(1);
    image.dataset.ty = ty.toFixed(1);
  } else {
    image.style.transform = "";
    image.dataset.scale = "1.00";
    image.dataset.tx = "0.0";
    image.dataset.ty = "0.0";
    if (image.dataset.zoom === "true") {
      image.dataset.zoom = "false";
    }
  }
  if (wasZoom !== zoomed && photo.has_live) {
    syncLivePhoto(photo, false);
  }
}

function handleZoomWheel(event, container, img) {
  if (state.activeView !== "review") return;
  event.preventDefault();
  const oldScale = state.zoomScale;
  const sensitivity = event.ctrlKey ? 0.012 : 0.0025;
  const delta = clampNum(event.deltaY, -180, 180);
  const factor = Math.exp(-delta * sensitivity);
  let nextScale = clampNum(oldScale * factor, ZOOM_MIN, ZOOM_MAX);
  if (nextScale <= 1.02 && delta > 0) {
    nextScale = ZOOM_MIN;
  }
  if (Math.abs(nextScale - oldScale) < 0.0005 && nextScale === oldScale) return;

  if (nextScale <= 1.001) {
    state.zoomScale = ZOOM_MIN;
    state.zoomPan = { x: 0, y: 0 };
    state.compareSlotOffsets.clear();
    applyZoomTransforms();
    return;
  }

  const rect = container.getBoundingClientRect();
  const cx = rect.left + rect.width / 2;
  const cy = rect.top + rect.height / 2;
  const ox = event.clientX - cx;
  const oy = event.clientY - cy;

  const { maxTx: oldMaxTx, maxTy: oldMaxTy } = zoomMaxTranslate(container, img, oldScale);
  const oldTx = state.zoomPan.x * oldMaxTx;
  const oldTy = state.zoomPan.y * oldMaxTy;
  const ix = (ox - oldTx) / oldScale;
  const iy = (oy - oldTy) / oldScale;

  const { maxTx: newMaxTx, maxTy: newMaxTy } = zoomMaxTranslate(container, img, nextScale);
  const newTx = ox - ix * nextScale;
  const newTy = oy - iy * nextScale;
  state.zoomScale = nextScale;
  state.zoomPan = {
    x: newMaxTx > 0 ? clampNum(newTx / newMaxTx, -1, 1) : 0,
    y: newMaxTy > 0 ? clampNum(newTy / newMaxTy, -1, 1) : 0,
  };
  if (oldScale <= 1.001 && nextScale > 1.001) {
    recordInteraction("zoom", { source: event.ctrlKey ? "pinch" : "wheel" });
  }
  applyZoomTransforms();
}

function focusCompareSlot(slotIdx) {
  const group = focusedGroup();
  if (!group || !isCompareActive(group)) return;
  if (slotIdx < 0 || slotIdx >= state.compareSlots.length) return;
  const photoId = state.compareSlots[slotIdx];
  if (photoId == null) return;
  state.compareFocusedSlot = slotIdx;
  const origIdx = group.photos.findIndex((p) => p.id === photoId);
  if (origIdx >= 0) {
    state.focus = { groupId: group.id, index: origIdx };
  }
  renderWorkbench();
  updateFocusRing();
  recordFocus();
}

function cycleCompareLayout() {
  const group = focusedGroup();
  if (!group || state.activeView !== "review") return;
  const active = activeGroupPhotos(group);
  if (active.length <= 1) {
    state.compareLayoutPref = 1;
    state.compareGroupLayout = null;
    showHud("当前仅 1 张保留照片", "muted");
    renderWorkbench();
    return;
  }
  const current = effectiveCompareCount(group);
  if (active.length === 2) {
    state.compareLayoutPref = current === 2 ? 1 : 2;
  } else {
    state.compareLayoutPref = current === 4 ? 1 : current === 1 ? 2 : 4;
  }
  state.compareGroupLayout = state.compareLayoutPref === 1 ? null : state.compareLayoutPref;
  const nextCount = effectiveCompareCount(group);
  showHud(nextCount === 4 ? "4 格对比" : nextCount === 2 ? "2 格对比" : "单图视图", "lock");
  renderWorkbench();
}

function toggleCompareSort() {
  state.compareSort = state.compareSort === "sharpness" ? "time" : "sharpness";
  saveCompareSort(state.compareSort);
  const group = focusedGroup();
  if (group) {
    syncComparePool(group, { forceRebuild: true });
  }
  showHud(state.compareSort === "sharpness" ? "已切为技术优先（无瑕疵 · 高清晰）" : "已切为时间序", "lock");
  renderWorkbench();
}

function predecodeNextGroup(list, currentGroup) {
  if (!Array.isArray(list) || !currentGroup) return;
  const pos = list.findIndex((g) => g.id === currentGroup.id);
  if (pos < 0 || pos + 1 >= list.length) return;
  const nextGroup = list[pos + 1];
  const candidates = activeGroupPhotos(nextGroup).filter((p) => !isVideoPhoto(p)).slice(0, 4);
  for (const photo of candidates) {
    const url = `/thumbs/${photo.id}?size=${STAGE_SIZE}`;
    if (predecodedUrls.has(url)) continue;
    if (predecodedUrls.size >= 64) {
      const first = predecodedUrls.values().next().value;
      if (first) predecodedUrls.delete(first);
    }
    predecodedUrls.add(url);
    const img = new Image();
    img.src = url;
    if (typeof img.decode === "function") {
      img.decode().catch(() => {});
    }
  }
}

function renderCompareGrid(group) {
  const grid = el("wb-compare-grid");
  if (!grid) return;
  const slots = state.compareSlots;
  grid.classList.toggle("is-dual", slots.length === 2);
  grid.classList.toggle("is-quad", slots.length >= 3);
  grid.dataset.count = String(slots.length);
  grid.textContent = "";

  slots.forEach((photoId, slotIdx) => {
    if (photoId == null) {
      const emptySlot = document.createElement("div");
      emptySlot.className = "compare-slot is-empty";
      emptySlot.dataset.slot = String(slotIdx);
      emptySlot.setAttribute("aria-hidden", "true");
      grid.append(emptySlot);
      return;
    }
    const photo = findPhoto(group, photoId);
    if (!photo) return;
    const isFocused = slotIdx === state.compareFocusedSlot;
    const isVideo = isVideoPhoto(photo);
    const isDrop = photo.decision === "drop";
    const isStar = photo.marks.includes("star");
    const isLock = photo.marks.includes("lock");

    const slot = document.createElement("div");
    slot.className = "compare-slot";
    if (isFocused) slot.classList.add("is-focused");
    if (isDrop) slot.classList.add("is-dropped");
    slot.dataset.slot = String(slotIdx);
    slot.dataset.photo = String(photo.id);
    slot.setAttribute("aria-current", String(isFocused));

    const media = document.createElement("div");
    media.className = "compare-slot-media";
    media.dataset.slot = String(slotIdx);
    const zoomed = state.zoom && !isVideo;
    media.classList.toggle("is-zoomed", zoomed);

    if (isVideo) {
      const vid = document.createElement("video");
      vid.className = "compare-slot-video";
      vid.muted = true;
      vid.loop = true;
      vid.playsInline = true;
      vid.src = `/video/${photo.id}`;
      vid.play().catch(() => {});
      media.append(vid);
      markPhotoViewedById(photo.id);
    } else {
      const img = document.createElement("img");
      img.className = "compare-slot-img";
      img.alt = shortName(photo.path);
      img.draggable = false;
      if (zoomed) {
        img.dataset.fullLoaded = "1";
        img.src = `/full/${photo.id}`;
      } else {
        img.dataset.fullLoaded = "0";
        img.src = `/thumbs/${photo.id}?size=${STAGE_SIZE}`;
      }
      img.addEventListener("load", () => {
        markPhotoViewedById(photo.id);
        if (state.zoom) applyZoomTransforms();
      });
      if (img.complete && img.naturalWidth > 0) {
        markPhotoViewedById(photo.id);
      }
      media.append(img);

      // 无模式滚轮/双指缩放（60fps 直接更新 transform，不触发全量重渲染）
      media.addEventListener("wheel", (event) => {
        handleZoomWheel(event, media, img);
      }, { passive: false });

      if (photo.has_live && !zoomed) {
        const liveVid = document.createElement("video");
        liveVid.className = "compare-slot-live";
        liveVid.muted = state.mediaMuted;
        liveVid.playsInline = true;
        liveVid.hidden = true;
        liveVid.addEventListener("ended", () => {
          liveVid.hidden = true;
          img.hidden = false;
        });
        liveVid.addEventListener("error", () => {
          liveVid.hidden = true;
          img.hidden = false;
        });
        media.append(liveVid);

        let slotHoverTimer = null;
        const startSlotLive = () => {
          if (state.zoom) return;
          if (!liveVid.getAttribute("src")) liveVid.src = `/live/${photo.id}`;
          liveVid.muted = state.mediaMuted;
          liveVid.hidden = false;
          img.hidden = true;
          try { liveVid.currentTime = 0; } catch { /* ignore */ }
          liveVid.play().catch(() => {
            liveVid.hidden = true;
            img.hidden = false;
          });
        };
        const stopSlotLive = () => {
          if (slotHoverTimer) {
            window.clearTimeout(slotHoverTimer);
            slotHoverTimer = null;
          }
          try { liveVid.pause(); } catch { /* ignore */ }
          liveVid.hidden = true;
          img.hidden = false;
        };
        media.addEventListener("pointerenter", (ev) => {
          if (ev.pointerType !== "mouse" || state.zoom) return;
          slotHoverTimer = window.setTimeout(startSlotLive, 250);
        });
        media.addEventListener("pointerleave", stopSlotLive);
      }
    }

    // 直接拖拽平移（任意放大倍数生效：普通拖拽同步全部槽位；Shift+拖拽微调当前槽位偏移）
    let suppressSlotClick = false;
    if (!isVideo) {
      const slotImg = media.querySelector(".compare-slot-img");
      let dragging = false;
      let moved = false;
      let originX = 0;
      let originY = 0;
      let startTx = 0;
      let startTy = 0;
      let startDx = 0;
      let startDy = 0;
      media.addEventListener("pointerdown", (event) => {
        if (!state.zoom || event.button !== 0) return;
        event.stopPropagation();
        dragging = true;
        moved = false;
        originX = event.clientX;
        originY = event.clientY;
        const { maxTx, maxTy } = zoomMaxTranslate(media, slotImg, state.zoomScale);
        startTx = state.zoomPan.x * maxTx;
        startTy = state.zoomPan.y * maxTy;
        const curOff = state.compareSlotOffsets.get(slotIdx) || { dx: 0, dy: 0 };
        startDx = curOff.dx;
        startDy = curOff.dy;
        media.setPointerCapture(event.pointerId);
        media.classList.add("is-panning");
      });
      media.addEventListener("pointermove", (event) => {
        if (!dragging) return;
        const deltaX = event.clientX - originX;
        const deltaY = event.clientY - originY;
        if (Math.abs(deltaX) > 3 || Math.abs(deltaY) > 3) moved = true;
        const { maxTx, maxTy } = zoomMaxTranslate(media, slotImg, state.zoomScale);
        if (event.shiftKey) {
          state.compareSlotOffsets.set(slotIdx, {
            dx: clampNum(startDx + deltaX, -maxTx * 2, maxTx * 2),
            dy: clampNum(startDy + deltaY, -maxTy * 2, maxTy * 2),
          });
          applyZoomTransforms();
          return;
        }
        state.zoomPan = {
          x: maxTx > 0 ? clampNum((startTx + deltaX) / maxTx, -1, 1) : 0,
          y: maxTy > 0 ? clampNum((startTy + deltaY) / maxTy, -1, 1) : 0,
        };
        applyZoomTransforms();
      });
      const endDrag = (event) => {
        if (!dragging) return;
        dragging = false;
        if (moved) suppressSlotClick = true;
        try { media.releasePointerCapture(event.pointerId); } catch { /* ignore */ }
        media.classList.remove("is-panning");
      };
      media.addEventListener("pointerup", endDrag);
      media.addEventListener("pointercancel", endDrag);
    }

    const head = document.createElement("div");
    head.className = "compare-slot-head";
    const leftBadges = document.createElement("div");
    leftBadges.className = "compare-slot-badges";
    const num = document.createElement("span");
    num.className = "compare-slot-num";
    num.textContent = String(slotIdx + 1);
    leftBadges.append(num);

    if (!isVideo && typeof photo.sharpness === "number" && Number.isFinite(photo.sharpness)) {
      const sharp = document.createElement("span");
      sharp.className = "compare-slot-sharpness";
      sharp.title = `客观清晰度：${photo.sharpness.toFixed(1)}`;
      sharp.textContent = `清晰度 ${Math.round(photo.sharpness)}`;
      leftBadges.append(sharp);
    }
    if (photo.has_live) {
      const livePill = document.createElement("button");
      livePill.type = "button";
      livePill.className = "compare-slot-pill is-live";
      livePill.textContent = "LIVE";
      livePill.title = "重播 Live Photo (V)";
      livePill.addEventListener("click", (ev) => {
        ev.stopPropagation();
        focusCompareSlot(slotIdx);
        replayCompareFocusedLive();
      });
      leftBadges.append(livePill);
    }
    if (isVideo) {
      const vidPill = document.createElement("span");
      vidPill.className = "compare-slot-pill is-video";
      vidPill.textContent = formatDuration(photo.duration_ms) || "VIDEO";
      leftBadges.append(vidPill);
    }

    const rightBadges = document.createElement("div");
    rightBadges.className = "compare-slot-badges";
    if (isStar) {
      const p = document.createElement("span");
      p.className = "compare-slot-pill is-star";
      p.textContent = "★";
      rightBadges.append(p);
    }
    if (isLock) {
      const p = document.createElement("span");
      p.className = "compare-slot-pill is-lock";
      p.textContent = "保护";
      rightBadges.append(p);
    }
    if (isDrop) {
      const p = document.createElement("span");
      p.className = "compare-slot-pill is-drop";
      p.textContent = "不要";
      rightBadges.append(p);
    }
    head.append(leftBadges, rightBadges);

    const foot = document.createElement("div");
    foot.className = "compare-slot-foot";
    const nameEl = document.createElement("span");
    nameEl.className = "compare-slot-name";
    nameEl.textContent = shortName(photo.path);
    const actions = document.createElement("div");
    actions.className = "compare-slot-actions";

    const starBtn = document.createElement("button");
    starBtn.type = "button";
    starBtn.className = isStar ? "compare-slot-btn is-active" : "compare-slot-btn";
    starBtn.textContent = isStar ? "★ 已星标" : "☆ 星标";
    starBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      state.compareFocusedSlot = slotIdx;
      const origIdx = group.photos.findIndex((p) => p.id === photo.id);
      if (origIdx >= 0) state.focus = { groupId: group.id, index: origIdx };
      recordInteraction("ui_click", { action: "slot_star" });
      await toggleFocusedMark("star");
    });

    const lockBtn = document.createElement("button");
    lockBtn.type = "button";
    lockBtn.className = isLock ? "compare-slot-btn is-active" : "compare-slot-btn";
    lockBtn.textContent = isLock ? "已保护" : "保护";
    lockBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      state.compareFocusedSlot = slotIdx;
      const origIdx = group.photos.findIndex((p) => p.id === photo.id);
      if (origIdx >= 0) state.focus = { groupId: group.id, index: origIdx };
      recordInteraction("ui_click", { action: "slot_lock" });
      await toggleFocusedMark("lock");
    });

    const dropBtn = document.createElement("button");
    dropBtn.type = "button";
    dropBtn.className = "compare-slot-btn is-danger";
    dropBtn.textContent = isDrop ? "恢复" : "不要";
    dropBtn.disabled = !isDrop && isLock;
    dropBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      state.compareFocusedSlot = slotIdx;
      const origIdx = group.photos.findIndex((p) => p.id === photo.id);
      if (origIdx >= 0) state.focus = { groupId: group.id, index: origIdx };
      recordInteraction("ui_click", { action: "slot_drop" });
      await toggleFocused();
    });

    actions.append(starBtn, lockBtn, dropBtn);
    foot.append(nameEl, actions);

    slot.append(media, head, foot);
    slot.addEventListener("click", () => {
      if (suppressSlotClick) {
        suppressSlotClick = false;
        return;
      }
      if (slotIdx !== state.compareFocusedSlot) {
        recordInteraction("ui_click", { action: "slot_focus" });
        focusCompareSlot(slotIdx);
      }
    });
    grid.append(slot);
  });

  if (state.zoom) {
    window.requestAnimationFrame(() => applyZoomTransforms());
  } else {
    const pill = el("wb-zoom-pill");
    if (pill) pill.hidden = true;
  }
}

function replayCompareFocusedLive() {
  const grid = el("wb-compare-grid");
  if (!grid || grid.hidden) return;
  const focused = grid.querySelector(`.compare-slot[data-slot="${state.compareFocusedSlot}"]`);
  if (!focused) return;
  const liveVid = focused.querySelector(".compare-slot-live");
  const img = focused.querySelector(".compare-slot-img");
  if (!liveVid || !img) return;
  const photoId = focused.dataset.photo;
  if (!liveVid.getAttribute("src")) liveVid.src = `/live/${photoId}`;
  liveVid.muted = state.mediaMuted;
  liveVid.hidden = false;
  img.hidden = true;
  try { liveVid.currentTime = 0; } catch { /* ignore */ }
  liveVid.play().catch(() => {
    liveVid.hidden = true;
    img.hidden = false;
  });
}

function hidePickUndoBar() {
  if (state.pickUndo && state.pickUndo.timerId) {
    window.clearTimeout(state.pickUndo.timerId);
  }
  state.pickUndo = null;
  const bar = el("pick-undo-bar");
  if (bar) bar.hidden = true;
}

function showPickUndoBar(info) {
  hidePickUndoBar();
  const bar = el("pick-undo-bar");
  const text = el("pick-undo-text");
  if (!bar || !text) return;
  text.textContent = info.message || `已淘汰 ${info.droppedCount} 张 · 撤回 (Z)`;
  bar.hidden = false;
  const timerId = window.setTimeout(() => {
    hidePickUndoBar();
  }, 5000);
  state.pickUndo = { ...info, timerId };
}

async function pickAndDropRest() {
  const group = focusedGroup();
  const photo = focusedPhoto();
  if (!group || !photo || state.activeView !== "review") return;
  const allActive = group.photos.filter((p) => p.decision !== "drop");
  const inCompare = isCompareActive(group);
  // 所见即所得：对比模式下仅作用于当前屏幕展示的槽位，绝不误删组内尚未看过的照片
  const displayedIds = inCompare
    ? state.compareSlots.filter((id) => id != null)
    : allActive.map((p) => p.id);
  const displayedSet = new Set(displayedIds);
  const scopeActive = allActive.filter((p) => displayedSet.has(p.id));
  if (scopeActive.length < 2) {
    showHud("本屏已无可淘汰的其余照片", "muted");
    return;
  }
  const keepIds = new Set();
  for (const p of scopeActive) {
    if (p.marks.includes("lock")) keepIds.add(p.id);
  }
  const starred = scopeActive.filter((p) => p.marks.includes("star"));
  if (starred.length > 0) {
    for (const p of starred) keepIds.add(p.id);
  } else {
    keepIds.add(photo.id);
  }
  const dropIds = scopeActive.filter((p) => !keepIds.has(p.id)).map((p) => p.id);
  if (dropIds.length === 0) {
    showHud("本屏其余照片均受保护或已星标", "lock");
    return;
  }

  const unseenActive = allActive.filter((p) => !displayedSet.has(p.id));
  const shouldAdvance = unseenActive.length === 0;

  const prevFocusIndex = state.focus ? state.focus.index : 0;
  const listBefore = reviewGroups();
  const posBefore = listBefore.findIndex((g) => g.id === group.id);
  const nextGroupBefore = posBefore >= 0 && posBefore + 1 < listBefore.length ? listBefore[posBefore + 1] : null;

  try {
    const response = await api("/api/decisions/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ photo_ids: dropIds }),
    });
    if (shouldAdvance) {
      await api(`/api/groups/${group.id}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "done" }),
      });
    }
    const applied = response.batch ? response.batch.applied : dropIds.length;
    const batchId = response.batch ? response.batch.id : null;

    if (shouldAdvance && nextGroupBefore) {
      state.focus = { groupId: nextGroupBefore.id, index: 0 };
      state.pendingNav = { dir: 1, crossedGroup: true };
      state.compareGroupId = null;
      resetZoomState();
    }
    await refresh();
    if (batchId !== null && applied > 0) {
      const message = unseenActive.length > 0
        ? `已淘汰 ${applied} 张 · 补进本组剩余 ${unseenActive.length} 张`
        : `已淘汰 ${applied} 张 · 已切下一组`;
      showPickUndoBar({
        undoKind: "batch",
        batchId,
        groupId: group.id,
        prevFocusIndex,
        droppedCount: applied,
        advancedGroup: shouldAdvance,
        message,
      });
    }
  } catch (error) {
    showRequestError(error);
  }
}

async function dropScreenInCompare() {
  const group = focusedGroup();
  if (!group || state.activeView !== "review" || !isCompareActive(group)) return;
  const allActive = group.photos.filter((p) => p.decision !== "drop");
  const displayedIds = state.compareSlots.filter((id) => id != null);
  const displayedSet = new Set(displayedIds);
  const dropIds = allActive
    .filter((p) => displayedSet.has(p.id) && !p.marks.includes("lock"))
    .map((p) => p.id);
  if (dropIds.length === 0) {
    showHud("本屏无可淘汰照片（均已保护）", "lock");
    return;
  }

  const unseenActive = allActive.filter((p) => !displayedSet.has(p.id));
  const remainingAfterDrop = allActive.length - dropIds.length;
  const shouldAdvance = remainingAfterDrop === 0;

  const prevFocusIndex = state.focus ? state.focus.index : 0;
  const listBefore = reviewGroups();
  const posBefore = listBefore.findIndex((g) => g.id === group.id);
  const nextGroupBefore = posBefore >= 0 && posBefore + 1 < listBefore.length ? listBefore[posBefore + 1] : null;

  try {
    const response = await api("/api/decisions/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ photo_ids: dropIds }),
    });
    if (shouldAdvance) {
      await api(`/api/groups/${group.id}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "done" }),
      });
    }
    const applied = response.batch ? response.batch.applied : dropIds.length;
    const batchId = response.batch ? response.batch.id : null;

    if (shouldAdvance && nextGroupBefore) {
      state.focus = { groupId: nextGroupBefore.id, index: 0 };
      state.pendingNav = { dir: 1, crossedGroup: true };
      state.compareGroupId = null;
      resetZoomState();
    }
    await refresh();
    if (batchId !== null && applied > 0) {
      const message = shouldAdvance
        ? `已淘汰本屏 ${applied} 张 · 已切下一组`
        : unseenActive.length > 0
          ? `已淘汰本屏 ${applied} 张 · 补进本组剩余 ${unseenActive.length} 张`
          : `已淘汰本屏 ${applied} 张`;
      showPickUndoBar({
        undoKind: "batch",
        batchId,
        groupId: group.id,
        prevFocusIndex,
        droppedCount: applied,
        advancedGroup: shouldAdvance,
        message,
      });
    }
  } catch (error) {
    showRequestError(error);
  }
}

async function undoPickAndDropRest() {
  if (!state.pickUndo) return;
  const { undoKind, batchId, photoId, groupId, prevFocusIndex, advancedGroup } = state.pickUndo;
  hidePickUndoBar();
  try {
    if (undoKind === "single" && photoId != null) {
      await api(`/api/decisions/${photoId}`, { method: "DELETE" });
    } else if (batchId != null) {
      await api(`/api/decisions/batch/${batchId}`, { method: "DELETE" });
    }
    if (advancedGroup) {
      try {
        await api(`/api/groups/${groupId}/review`, { method: "DELETE" });
      } catch {
        // 忽略撤销组复核状态失败
      }
      state.focus = { groupId, index: prevFocusIndex };
      state.compareGroupId = null;
      resetZoomState();
    }
    await refresh();
    if (state.activeView === "review") {
      showHud("已撤回本屏淘汰", "lock");
    }
  } catch (error) {
    showRequestError(error);
  }
}

// ------------------------------------------------------------------ 看片暗房

function openWorkbench(group, index) {
  if (state.wbFilter === "unreviewed" && reviewOf(group.id) === "done"
      && !state.wbSessionSeenGroupIds.has(group.id)) {
    state.wbFilter = "all";
  }
  const safeIndex = Math.max(0, index);
  const chosen = group.photos[safeIndex];
  state.pendingComparePreferId = chosen ? chosen.id : null;
  state.compareGroupId = null;
  state.focus = { groupId: group.id, index: safeIndex };
  resetZoomState();
  const image = el("wb-img-b");
  if (image.complete && !image.naturalWidth) delete image.dataset.photo;
  window.scrollTo({ top: 0, behavior: "instant" });
  updateFocusRing();
  setActiveView("review");
}

function closeWorkbench() {
  if (state.activeView !== "review") return;
  setActiveView("grid");
  updateFocusRing(true);
  const photo = focusedPhoto();
  const tile = photo && clusterEls.get(state.focus.groupId)?.photos.get(photo.id)?.card;
  (tile?.querySelector(".photo-open") || el("view-grid")).focus({ preventScroll: true });
}

function renderWorkbenchFilterBar() {
  const all = groups();
  const unreviewedCount = all.filter((g) => reviewOf(g.id) !== "done").length;
  el("wb-unreviewed-count").textContent = String(unreviewedCount);
  el("wb-all-count").textContent = String(all.length);
  el("wb-filter-unreviewed").setAttribute("aria-pressed", String(state.wbFilter === "unreviewed"));
  el("wb-filter-all").setAttribute("aria-pressed", String(state.wbFilter === "all"));
}

function renderWorkbench() {
  if (state.activeView !== "review") return;
  renderWorkbenchFilterBar();
  const list = reviewGroups();
  const group = focusedGroup();
  let photo = focusedPhoto();
  const hasContent = Boolean(group && photo && list.some((entry) => entry.id === group.id));
  el("wb-empty").hidden = hasContent;
  el("wb-strip").hidden = !hasContent;
  const stripWrap = el("wb-strip-wrap");
  if (stripWrap) stripWrap.hidden = !hasContent;
  document.querySelector("#workbench .wb-foot").hidden = !hasContent;
  if (!hasContent) {
    el("wb-slot").hidden = true;
    if (el("wb-compare-grid")) {
      stopCompareVideos();
      el("wb-compare-grid").hidden = true;
    }
    if (el("wb-compare-layout")) el("wb-compare-layout").hidden = true;
    if (el("wb-compare-sort")) el("wb-compare-sort").hidden = true;
    if (el("wb-pick-rest")) el("wb-pick-rest").hidden = true;
    el("wb-queue").hidden = true;
    el("wb-info-panel").hidden = true;
    el("wb-trim-bar").hidden = true;
    const allCount = groups().length;
    el("wb-title").textContent = allCount ? "待看收件箱已清空" : "还没有分组";
    el("wb-position").textContent = allCount ? `共 ${allCount} 组已全部看完` : "请先执行 cull scan && cull group";
    el("wb-empty-title").textContent = allCount ? "待看收件箱已清空" : "还没有可看的照片组";
    el("wb-empty-sub").textContent = allCount
      ? `共 ${allCount} 组历史照片都看完了；后续追加新图并重扫后会自动出现在这里。`
      : "请先在目录上执行 cull scan && cull group。";
    el("wb-show-all").hidden = allCount === 0;
    el("wb-continue").hidden = true;
    cancelDarkroomFilmstripPrefetch();
    return;
  }

  const preferId = state.pendingComparePreferId ?? (state.compareGroupId !== group.id ? photo.id : null);
  state.pendingComparePreferId = null;
  const compareCount = syncComparePool(group, { preferPhotoId: preferId });
  const inCompare = compareCount > 1;
  photo = focusedPhoto() || photo;

  const activeCount = activeGroupPhotos(group).length;
  const layoutBtn = el("wb-compare-layout");
  const layoutLabel = el("wb-compare-layout-label");
  if (layoutBtn && layoutLabel) {
    layoutBtn.hidden = group.size <= 1 || activeCount <= 1;
    layoutLabel.textContent = compareCount >= 3 ? "4 格" : compareCount === 2 ? "2 格" : "单图";
  }
  const sortBtn = el("wb-compare-sort");
  const sortLabel = el("wb-compare-sort-label");
  if (sortBtn && sortLabel) {
    sortBtn.hidden = group.size <= 1;
    const isSharp = state.compareSort === "sharpness";
    sortBtn.setAttribute("aria-pressed", String(isSharp));
    sortLabel.textContent = isSharp ? "技术优先" : "时间序";
  }
  const pickRestBtn = el("wb-pick-rest");
  if (pickRestBtn) {
    pickRestBtn.hidden = activeCount < 2;
  }

  const ordered = sortedGroupPhotos(group);
  const index = Math.max(0, ordered.findIndex((p) => p.id === photo.id));
  const position = list.findIndex((entry) => entry.id === group.id);
  const review = state.session && state.session.review;
  const counts = (review && review.counts) || { done: 0, total: groups().length };
  const remaining = Math.max(0, counts.total - counts.done);

  el("wb-title").textContent = `第 ${index + 1} / ${group.size} 张`;
  el("wb-position").textContent =
    `第 ${position + 1} / ${list.length} 组` +
    (remaining > 0 ? ` · 还剩 ${remaining} 组未看` : " · 全部已看完");
  el("wb-continue").hidden = remaining === 0;

  el("wb-fit").setAttribute("aria-pressed", String(!state.zoom));
  el("wb-100").setAttribute("aria-pressed", String(state.zoom));
  el("wb-info-toggle").setAttribute("aria-expanded", String(state.info));
  el("wb-queue").hidden = !state.queueOpen;
  el("wb-queue-toggle").setAttribute("aria-expanded", String(state.queueOpen));

  const nav = state.pendingNav;
  state.pendingNav = null;

  renderQueue(list, group);
  const compareGrid = el("wb-compare-grid");
  if (inCompare && compareGrid) {
    stopDarkroomMedia();
    renderVideoTrimBar(photo, true);
    el("wb-slot").hidden = true;
    compareGrid.hidden = false;
    el("wb-img-b").dataset.photo = String(photo.id);
    const hasPhotoSlot = state.compareSlots.some((id) => {
      const p = findPhoto(group, id);
      return p && !isVideoPhoto(p);
    });
    el("wb-100").disabled = !hasPhotoSlot;
    if (!hasPhotoSlot && state.zoom) {
      state.zoom = false;
      el("wb-fit").setAttribute("aria-pressed", "true");
      el("wb-100").setAttribute("aria-pressed", "false");
    }
    renderCompareGrid(group);
  } else {
    if (compareGrid) {
      stopCompareVideos();
      compareGrid.hidden = true;
    }
    el("wb-slot").hidden = false;
    paintStage(photo, nav);
  }
  renderGroupDots(group, photo);
  el("wb-cap-b").textContent = shortName(photo.path);
  renderStrip(list, group, photo);
  if (nav && nav.crossedGroup) {
    showGroupAnchor(group, position, list.length);
  }
  renderWorkbenchCounts(group);
  renderInfoPanel(photo);
  predecodeNextGroup(list, group);
  el("wb-skip").disabled = position < 0 || position === list.length - 1;
  el("wb-prev-photo").disabled = position <= 0 && index === 0;
  el("wb-next-photo").disabled = position === list.length - 1 && index === group.size - 1;

  const drop = photo.decision === "drop";
  const locked = photo.marks.includes("lock");
  el("wb-star").setAttribute("aria-pressed", String(photo.marks.includes("star")));
  el("wb-lock").setAttribute("aria-pressed", String(locked));
  el("wb-lock").disabled = drop;

  const status = el("wb-photo-state");
  status.textContent = drop ? "已标不要" : locked ? "已保护"
    : photo.decision === "keep" ? "已标保留" : "默认保留";
  status.classList.toggle("is-drop", drop);
  status.classList.toggle("is-lock", !drop && locked);

  el("wb-drop-label").textContent = drop ? "恢复保留" : "不要";
  el("wb-drop").classList.toggle("is-drop", drop);
  el("wb-drop").disabled = !drop && locked;
  scheduleAdjacentFilmstripPrefetch();
}

function syncMediaMuteUI() {
  const muted = state.mediaMuted;
  const video = el("wb-video");
  const live = el("wb-live-video");
  if (video) video.muted = muted;
  if (live) live.muted = muted;
  const iconHref = muted ? "#icon-volume-x" : "#icon-volume-2";
  const label = muted ? "静音" : "有声";
  for (const prefix of ["wb-live-mute", "wb-video-mute"]) {
    const btn = el(prefix);
    const icon = el(`${prefix}-icon`);
    const text = el(`${prefix}-label`);
    if (btn) {
      btn.setAttribute("aria-pressed", String(muted));
      btn.title = muted ? "开启声音 (M)" : "静音 (M)";
    }
    if (icon) icon.setAttribute("href", iconHref);
    if (text) text.textContent = label;
  }
}

function toggleMediaMute() {
  state.mediaMuted = !state.mediaMuted;
  saveMediaMuted(state.mediaMuted);
  syncMediaMuteUI();
  showHud(state.mediaMuted ? "已静音" : "已开启声音", state.mediaMuted ? "muted" : "lock");
}

function syncDarkroomVideoPlayUI() {
  const video = el("wb-video");
  const paused = !video || video.paused;
  const label = el("wb-video-play-label");
  if (label) label.textContent = paused ? "播放" : "暂停";
  const btn = el("wb-scrubber-play");
  const icon = el("wb-scrubber-play-icon");
  if (btn) {
    btn.setAttribute("aria-label", paused ? "播放" : "暂停");
    btn.title = paused ? "播放 (Space)" : "暂停 (Space)";
    btn.setAttribute("aria-pressed", String(!paused));
  }
  if (icon) icon.setAttribute("href", paused ? "#icon-play" : "#icon-pause");
}

function toggleDarkroomVideoPlay() {
  const video = el("wb-video");
  const photo = focusedPhoto();
  if (!video || !isVideoPhoto(photo) || video.hidden) return;
  if (video.paused) {
    video.play().catch(() => {});
    showHud("播放", "lock");
  } else {
    video.pause();
    showHud("暂停", "muted");
  }
  syncDarkroomVideoPlayUI();
}

function trimDisplayRange(photo) {
  const base = trimmedRange(photo);
  if (!base.duration) return base;
  const drag = state.trimDragRange;
  if (drag && drag.photoId === photo.id) {
    const start = Math.max(0, Math.min(base.duration, Math.round(Number(drag.start) || 0)));
    const end = Math.max(0, Math.min(base.duration, Math.round(Number(drag.end) || 0)));
    return { duration: base.duration, start, end, active: true };
  }
  return base;
}

function syncScrubberPlayhead(video = el("wb-video"), overrideMs = null) {
  const photo = focusedPhoto();
  const duration = trimDurationMs(photo);
  const playhead = el("wb-scrubber-playhead");
  const timeEl = el("wb-scrubber-time");
  const track = el("wb-filmstrip-track");
  if (!duration) {
    if (playhead) playhead.style.left = "0%";
    if (timeEl) timeEl.textContent = "0:00 / 0:00";
    if (track) {
      track.setAttribute("aria-valuenow", "0");
      track.setAttribute("aria-valuetext", "0:00 / 0:00");
    }
    return;
  }
  const rawMs = overrideMs !== null && overrideMs !== undefined
    ? Number(overrideMs)
    : (video && video.currentTime ? video.currentTime : 0) * 1000;
  const currentMs = Math.max(0, Math.min(duration, Math.round(Number(rawMs) || 0)));
  const pct = (currentMs / duration) * 100;
  if (playhead) playhead.style.left = `${pct}%`;
  const text = `${formatDuration(currentMs) || "0:00"} / ${formatDuration(duration) || "0:00"}`;
  if (timeEl) timeEl.textContent = text;
  if (track) {
    track.setAttribute("aria-valuenow", String(Math.round(pct)));
    track.setAttribute("aria-valuetext", text);
  }
}

function renderVideoTrimGeometry(photo = focusedPhoto()) {
  if (!photo || !isVideoPhoto(photo)) return;
  const range = trimDisplayRange(photo);
  const duration = range.duration;
  const disabled = !duration;
  const dragging = Boolean(state.trimHandleDragging)
    && Boolean(state.trimDragRange)
    && state.trimDragRange.photoId === photo.id;
  const active = !disabled && range.active;
  const showTrimUI = !disabled && (active || dragging);
  const bar = el("wb-trim-bar");
  if (bar) bar.classList.toggle("is-disabled", disabled);
  const track = el("wb-filmstrip-track");
  if (track) {
    track.classList.toggle("is-disabled", disabled);
    track.setAttribute("aria-disabled", String(disabled));
  }
  const startHandle = el("wb-trim-handle-start");
  const endHandle = el("wb-trim-handle-end");
  for (const [handle, kind] of [[startHandle, "start"], [endHandle, "end"]]) {
    if (!handle) continue;
    handle.disabled = disabled;
    handle.classList.toggle("is-active", showTrimUI);
    handle.classList.toggle(
      "is-dragging",
      dragging && state.trimHandleKind === kind
    );
  }
  const startPct = disabled ? 0 : (range.start / duration) * 100;
  const endPct = disabled ? 100 : (range.end / duration) * 100;
  if (startHandle) {
    startHandle.style.left = `clamp(0px, calc(${startPct}% - 9px), calc(100% - 18px))`;
  }
  if (endHandle) {
    endHandle.style.left = `clamp(0px, calc(${endPct}% - 9px), calc(100% - 18px))`;
  }
  const windowEl = el("wb-trim-window");
  if (windowEl) {
    windowEl.hidden = !showTrimUI;
    if (showTrimUI) {
      windowEl.style.left = `${startPct}%`;
      windowEl.style.width = `${Math.max(0, endPct - startPct)}%`;
    }
  }
  const maskLeft = el("wb-trim-mask-left");
  const maskRight = el("wb-trim-mask-right");
  if (maskLeft) {
    maskLeft.hidden = !showTrimUI;
    if (showTrimUI) maskLeft.style.width = `${startPct}%`;
  }
  if (maskRight) {
    maskRight.hidden = !showTrimUI;
    if (showTrimUI) maskRight.style.width = `${Math.max(0, 100 - endPct)}%`;
  }
  const meta = el("wb-trim-meta");
  if (meta) meta.hidden = !(showTrimUI || disabled);
  const label = el("wb-trim-range-label");
  if (label) {
    label.textContent = disabled
      ? "时长未知"
      : `${formatTrimClock(range.start)} – ${formatTrimClock(range.end)}`;
  }
  const savedEl = el("wb-trim-saved");
  if (savedEl) {
    if (disabled) {
      savedEl.textContent = "—";
    } else if (dragging) {
      savedEl.textContent = "松手保存裁剪";
    } else if (!active) {
      savedEl.textContent = "";
    } else {
      const saved = trimEstimatedSavedBytes(photo.id);
      savedEl.textContent = saved === null ? "已设置裁剪" : `预计释放 ${formatBytes(saved)}`;
    }
  }
  const hint = el("wb-trim-hint");
  if (hint) {
    hint.textContent = disabled
      ? "视频时长未知，暂不能裁剪"
      : "无损流拷贝起点将吸附最近关键帧（约 0.5–2 秒误差）";
  }
  const clearBtn = el("wb-trim-clear");
  if (clearBtn) clearBtn.disabled = disabled;
  const video = el("wb-video");
  if (video) video.loop = !(active && !disabled);
}

function renderVideoTrimBar(photo = focusedPhoto(), inCompare = false) {
  const bar = el("wb-trim-bar");
  if (!bar) return;
  if (!photo || !isVideoPhoto(photo) || inCompare || isCompareActive()) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  if (state.trimDragRange && state.trimDragRange.photoId !== photo.id) {
    state.trimDragRange = null;
  }
  const film = el("wb-filmstrip-img");
  const track = el("wb-filmstrip-track");
  if (film && track) {
    const key = String(photo.id);
    if (film.dataset.photo !== key) {
      film.dataset.photo = key;
      film.hidden = true;
      film.classList.remove("is-loaded");
      track.classList.remove("has-filmstrip");
      track.classList.add("is-loading-filmstrip");
      track.style.setProperty(
        "--filmstrip-poster", `url("/thumbs/${photo.id}?size=160")`
      );
      film.onload = () => {
        if (film.dataset.photo !== key) return;
        film.hidden = false;
        film.classList.add("is-loaded");
        track.classList.add("has-filmstrip");
        track.classList.remove("is-loading-filmstrip");
        track.style.removeProperty("--filmstrip-poster");
      };
      film.onerror = () => {
        if (film.dataset.photo !== key) return;
        film.hidden = true;
        film.classList.remove("is-loaded");
        track.classList.remove("has-filmstrip");
        track.classList.remove("is-loading-filmstrip");
        track.style.removeProperty("--filmstrip-poster");
      };
      film.src = `/thumbs/${photo.id}/filmstrip`;
    }
  }
  renderVideoTrimGeometry(photo);
  syncScrubberPlayhead(el("wb-video"));
}

function trimPointFromClientX(clientX) {
  const track = el("wb-filmstrip-track");
  const photo = focusedPhoto();
  const duration = trimDurationMs(photo);
  if (!track || !duration) return null;
  const rect = track.getBoundingClientRect();
  const ratio = rect.width > 0 ? clampNum((clientX - rect.left) / rect.width, 0, 1) : 0;
  return { ratio, ms: Math.round(ratio * duration) };
}

function seekScrubberToMs(ms) {
  const video = el("wb-video");
  const photo = focusedPhoto();
  const duration = trimDurationMs(photo);
  if (!video || !duration) return;
  const clamped = Math.max(0, Math.min(duration, Math.round(Number(ms) || 0)));
  try {
    video.currentTime = clamped / 1000;
  } catch {
    // 未就绪媒体不支持 seek 时静默忽略
  }
  syncScrubberPlayhead(video, clamped);
}

function syncVideoTrimLoop(video) {
  if (!video) return;
  if (state.scrubberDragging || state.trimHandleDragging) return;
  const photo = focusedPhoto();
  if (!photo || !isVideoPhoto(photo) || !photo.trim || isCompareActive()) return;
  if (video.paused) return;
  const range = trimmedRange(photo);
  if (!range.active) return;
  const currentMs = (video.currentTime || 0) * 1000;
  if (currentMs >= range.end) {
    try {
      video.currentTime = range.start / 1000;
    } catch {
      // 未就绪媒体不支持 seek 时静默忽略
    }
    syncScrubberPlayhead(video, range.start);
  }
}

async function commitVideoTrim(photo, startMs, endMs, { hudLabel = "" } = {}) {
  if (!photo || !isVideoPhoto(photo)) return false;
  const duration = trimDurationMs(photo);
  if (!duration) {
    showHud("视频时长未知，无法裁剪", "muted");
    renderVideoTrimBar(focusedPhoto() || photo);
    return false;
  }
  const start = Math.round(Number(startMs));
  const end = Math.round(Number(endMs));
  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start
      || end > duration || (start === 0 && end === duration)) {
    showHud("裁剪区间无效：需保留非全长的有效片段", "muted");
    renderVideoTrimBar(focusedPhoto() || photo);
    return false;
  }
  try {
    const body = await api(`/api/photos/${photo.id}/trim`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ start_ms: start, end_ms: end }),
    });
    photo.trim = { start_ms: body.start_ms, end_ms: body.end_ms };
    state.trimSavedById[photo.id] = body.estimated_saved_bytes;
    state.trimPreview = null;
    const current = focusedPhoto();
    if (current && current.id === photo.id) {
      renderVideoTrimBar(current);
      syncVideoTrimLoop(el("wb-video"));
    }
    if (hudLabel) showHud(hudLabel, "lock");
    renderTrashBadge();
    return true;
  } catch (error) {
    showRequestError(error);
    showHud("裁剪设置失败", "drop");
    renderVideoTrimBar(focusedPhoto() || photo);
    return false;
  }
}

async function clearVideoTrimForPhoto(photo, { render = true } = {}) {
  if (!photo || !isVideoPhoto(photo)) return false;
  try {
    await api(`/api/photos/${photo.id}/trim`, { method: "DELETE" });
    photo.trim = null;
    delete state.trimSavedById[photo.id];
    state.trimPreview = null;
    showHud("已清除裁剪", "muted");
    if (render) renderVideoTrimBar(focusedPhoto() || photo);
    renderTrashBadge();
    return true;
  } catch (error) {
    showRequestError(error);
    return false;
  }
}

async function clearFocusedVideoTrim() {
  const photo = focusedPhoto();
  if (!photo || !isVideoPhoto(photo)) return;
  await clearVideoTrimForPhoto(photo);
}

async function applyVideoTrimPoint(kind) {
  const photo = focusedPhoto();
  if (!photo || !isVideoPhoto(photo)) return;
  const duration = trimDurationMs(photo);
  if (!duration) {
    showHud("视频时长未知，无法裁剪", "muted");
    return;
  }
  const video = el("wb-video");
  const currentMs = Math.round((video && video.currentTime ? video.currentTime : 0) * 1000);
  const clamped = Math.min(duration, Math.max(0, currentMs));
  const existing = trimmedRange(photo);
  const start = kind === "in" ? clamped : (existing.active ? existing.start : 0);
  const end = kind === "out" ? clamped : (existing.active ? existing.end : duration);
  await commitVideoTrim(photo, start, end, {
    hudLabel: kind === "in"
      ? `裁剪起点 ${formatTrimClock(start)}`
      : `裁剪终点 ${formatTrimClock(end)}`,
  });
}

async function finishTrimHandleDrag(photo, start, end, dragRange) {
  const duration = trimDurationMs(photo);
  if (!duration) return;
  const wasTrimmed = Boolean(photo.trim);
  const full = start === 0 && end >= duration;
  try {
    if (full) {
      if (wasTrimmed) await clearVideoTrimForPhoto(photo, { render: false });
      return;
    }
    const existing = photo.trim;
    if (existing && Number(existing.start_ms) === start && Number(existing.end_ms) === end) {
      return;
    }
    await commitVideoTrim(photo, start, end, {
      hudLabel: `裁剪区间 ${formatTrimClock(start)} – ${formatTrimClock(end)}`,
    });
  } finally {
    if (state.trimDragRange === dragRange) {
      state.trimDragRange = null;
    }
    const current = focusedPhoto();
    if (current && current.id === photo.id && !state.trimHandleDragging) {
      renderVideoTrimBar(current);
    }
  }
}

function beginTrimHandleDrag(kind, event) {
  if (event.button !== undefined && event.button !== 0) return;
  const photo = focusedPhoto();
  const duration = trimDurationMs(photo);
  if (!photo || !isVideoPhoto(photo) || !duration) return;
  event.preventDefault();
  event.stopPropagation();
  const base = trimmedRange(photo);
  state.trimHandleDragging = true;
  state.trimHandleKind = kind;
  state.trimDragRange = { photoId: photo.id, start: base.start, end: base.end };
  const handle = el(kind === "start" ? "wb-trim-handle-start" : "wb-trim-handle-end");
  if (handle) {
    try {
      handle.setPointerCapture(event.pointerId);
    } catch {
      // 合成事件没有活动指针时忽略捕获失败
    }
  }
  renderVideoTrimGeometry(photo);
}

function moveTrimHandleDrag(kind, event) {
  if (!state.trimHandleDragging || state.trimHandleKind !== kind) return;
  const photo = focusedPhoto();
  const duration = trimDurationMs(photo);
  const range = state.trimDragRange;
  if (!photo || !isVideoPhoto(photo) || !duration || !range || range.photoId !== photo.id) {
    return;
  }
  event.preventDefault();
  event.stopPropagation();
  const point = trimPointFromClientX(event.clientX);
  if (!point) return;
  if (kind === "start") {
    range.start = Math.max(0, Math.min(range.end - 1, point.ms));
  } else {
    range.end = Math.min(duration, Math.max(range.start + 1, point.ms));
  }
  renderVideoTrimGeometry(photo);
  seekScrubberToMs(kind === "start" ? range.start : range.end);
}

function endTrimHandleDrag(kind, event, cancelled = false) {
  if (!state.trimHandleDragging || state.trimHandleKind !== kind) return;
  event.preventDefault();
  event.stopPropagation();
  const handle = el(kind === "start" ? "wb-trim-handle-start" : "wb-trim-handle-end");
  if (handle) {
    try {
      handle.releasePointerCapture(event.pointerId);
    } catch {
      // 忽略未捕获指针
    }
    handle.classList.remove("is-dragging");
  }
  state.trimHandleDragging = false;
  state.trimHandleKind = null;
  const photo = focusedPhoto();
  const range = state.trimDragRange;
  if (cancelled || !photo || !range || range.photoId !== photo.id) {
    state.trimDragRange = null;
    renderVideoTrimBar(photo);
    return;
  }
  const start = Math.round(range.start);
  const end = Math.round(range.end);
  void finishTrimHandleDrag(photo, start, end, range);
}

function startScrubberDrag(event) {
  if (event.button !== undefined && event.button !== 0) return;
  if (event.target && event.target.closest(".wb-trim-handle")) return;
  const photo = focusedPhoto();
  if (!photo || !isVideoPhoto(photo) || !trimDurationMs(photo)) return;
  event.preventDefault();
  state.scrubberDragging = true;
  const track = el("wb-filmstrip-track");
  if (track) {
    try {
      track.setPointerCapture(event.pointerId);
    } catch {
      // 合成事件没有活动指针时忽略捕获失败
    }
  }
  const point = trimPointFromClientX(event.clientX);
  if (point) seekScrubberToMs(point.ms);
}

function moveScrubberDrag(event) {
  if (!state.scrubberDragging) return;
  event.preventDefault();
  const point = trimPointFromClientX(event.clientX);
  if (point) seekScrubberToMs(point.ms);
}

function endScrubberDrag(event) {
  if (!state.scrubberDragging) return;
  state.scrubberDragging = false;
  const track = el("wb-filmstrip-track");
  if (track) {
    try {
      track.releasePointerCapture(event.pointerId);
    } catch {
      // 忽略未捕获指针
    }
  }
}

function abortPendingCompat() {
  if (state.compatAbort) {
    try {
      state.compatAbort.abort();
    } catch {
      // 忽略已中止异常
    }
    state.compatAbort = null;
  }
  const loading = el("wb-compat-loading");
  if (loading) loading.hidden = true;
}

async function probeAndSwitchCompat(url, token) {
  abortPendingCompat();
  const controller = new AbortController();
  state.compatAbort = controller;
  const loading = el("wb-compat-loading");
  if (loading) loading.hidden = false;
  try {
    const res = await fetch(url, {
      headers: { Range: "bytes=0-1" },
      signal: controller.signal,
    });
    if (token !== state.mediaToken) return { aborted: true };
    if (loading) loading.hidden = true;
    state.compatAbort = null;
    return { aborted: false, ok: res.ok, status: res.status };
  } catch (err) {
    if (state.compatAbort === controller) {
      state.compatAbort = null;
      if (loading) loading.hidden = true;
    }
    if (err && err.name === "AbortError") return { aborted: true };
    if (token !== state.mediaToken) return { aborted: true };
    return { aborted: false, ok: false, status: 0 };
  }
}

function applyPendingVideoSeek(video) {
  if (!video || state.pendingSeekMs === null || state.pendingSeekMs === undefined) return;
  const targetMs = Number(state.pendingSeekMs);
  state.pendingSeekMs = null;
  if (!Number.isFinite(targetMs) || targetMs < 0) return;
  video.dataset.seekedMs = String(Math.round(targetMs));
  try {
    video.currentTime = targetMs / 1000;
  } catch {
    // 假流或未就绪媒体无法 seek 时静默忽略
  }
}

function stopDarkroomVideo() {
  state.pendingSeekMs = null;
  state.scrubberDragging = false;
  state.trimHandleDragging = false;
  state.trimHandleKind = null;
  state.trimDragRange = null;
  const video = el("wb-video");
  const controls = el("wb-video-controls");
  const fallback = el("wb-video-fallback");
  if (video) {
    try {
      video.pause();
    } catch {
      // 忽略未就绪视频的 pause 异常
    }
    video.hidden = true;
    if (video.dataset.photo) {
      video.removeAttribute("src");
      video.dataset.photo = "";
      video.dataset.compatTried = "";
      video.dataset.failed = "";
      video.load();
    }
  }
  if (controls) controls.hidden = true;
  if (fallback) fallback.hidden = true;
  const trimBar = el("wb-trim-bar");
  if (trimBar) trimBar.hidden = true;
}

function clearLiveHoverTimer() {
  if (state.liveHoverTimer) {
    window.clearTimeout(state.liveHoverTimer);
    state.liveHoverTimer = null;
  }
}

function stopLiveMotionToStill() {
  const video = el("wb-live-video");
  const image = el("wb-img-b");
  if (!video) return;
  try {
    video.pause();
  } catch {
    // 忽略暂停异常
  }
  video.hidden = true;
  if (image) image.hidden = false;
}

function stopLiveVideo() {
  clearLiveHoverTimer();
  state.liveHovering = false;
  state.liveHolding = false;
  const video = el("wb-live-video");
  const image = el("wb-img-b");
  const controls = el("wb-live-controls");
  const badge = el("wb-live-badge");
  const muteBtn = el("wb-live-mute");
  const fallback = el("wb-live-fallback");
  if (!video) return;
  try {
    video.pause();
  } catch {
    // 忽略未就绪视频的 pause 异常
  }
  video.hidden = true;
  if (image) image.hidden = false;
  if (controls) controls.hidden = true;
  if (badge) badge.hidden = true;
  if (muteBtn) muteBtn.hidden = true;
  if (fallback) fallback.hidden = true;
}

function stopDarkroomMedia() {
  state.mediaToken += 1;
  abortPendingCompat();
  stopDarkroomVideo();
  stopLiveVideo();
}

function showDarkroomVideoFallback(message, showSetupBtn = false) {
  const box = el("wb-video-fallback");
  const text = el("wb-video-fallback-text");
  const btn = el("wb-video-fallback-setup");
  if (!box || !text) return;
  text.textContent = message;
  if (btn) btn.hidden = !showSetupBtn;
  box.hidden = false;
}

async function triggerDarkroomVideoCompat() {
  const video = el("wb-video");
  if (!video || !video.dataset.photo || video.dataset.failed === "1") return;
  const photoId = video.dataset.photo;
  const token = state.mediaToken;
  if (video.dataset.compatTried === "1") {
    video.dataset.failed = "1";
    showDarkroomVideoFallback("当前视频无法解码播放，可尝试在系统播放器中查看", false);
    return;
  }
  video.dataset.compatTried = "1";
  const compatUrl = `/video/${photoId}?compat=1`;
  const result = await probeAndSwitchCompat(compatUrl, token);
  if (result.aborted || token !== state.mediaToken || video.dataset.photo !== photoId) return;
  if (result.ok) {
    video.muted = state.mediaMuted;
    const compatPhoto = focusedPhoto();
    video.loop = !(compatPhoto && trimmedRange(compatPhoto).active);
    video.src = compatUrl;
    video.hidden = false;
    const p = video.play();
    if (p && typeof p.catch === "function") p.catch(() => {});
    syncDarkroomVideoPlayUI();
  } else if (result.status === 501) {
    video.dataset.failed = "1";
    showDarkroomVideoFallback("当前浏览器不支持此视频编码，启用视频支持可自动兼容播放", true);
  } else {
    video.dataset.failed = "1";
    showDarkroomVideoFallback("当前视频兼容播放准备失败，可尝试在系统播放器中查看", false);
  }
}

async function triggerLiveVideoCompat() {
  const video = el("wb-live-video");
  const image = el("wb-img-b");
  const fallback = el("wb-live-fallback");
  if (!video || !image || !fallback || !video.dataset.photo || video.dataset.failed === "1") return;
  const photoId = video.dataset.photo;
  const token = state.mediaToken;
  if (video.dataset.compatTried === "1") {
    video.dataset.failed = "1";
    video.hidden = true;
    image.hidden = false;
    fallback.textContent = "当前浏览器不支持 HEVC 动态预览，已切回静态图";
    fallback.hidden = false;
    return;
  }
  video.dataset.compatTried = "1";
  const compatUrl = `/live/${photoId}?compat=1`;
  const result = await probeAndSwitchCompat(compatUrl, token);
  if (result.aborted || token !== state.mediaToken || video.dataset.photo !== photoId) return;
  if (result.ok) {
    video.dataset.compatReady = "1";
    video.muted = state.mediaMuted;
    video.src = compatUrl;
    video.currentTime = 0;
    video.hidden = false;
    image.hidden = true;
    fallback.hidden = true;
    const p = video.play();
    if (p && typeof p.catch === "function") {
      p.catch(() => {
        if (video.dataset.photo === photoId && video.dataset.failed !== "1") {
          video.hidden = true;
          image.hidden = false;
        }
      });
    }
  } else {
    video.dataset.failed = "1";
    video.hidden = true;
    image.hidden = false;
    fallback.textContent = result.status === 501
      ? "当前浏览器不支持 HEVC 动态预览，已切回静态图（可在图库启用视频支持）"
      : "当前浏览器不支持 HEVC 动态预览，已切回静态图";
    fallback.hidden = false;
  }
}

function paintStage(photo, nav = null) {
  const image = el("wb-img-b");
  const video = el("wb-video");
  const frame = image.parentElement;
  const isVideo = isVideoPhoto(photo);
  const photoChanged = image.dataset.photo !== String(photo.id);

  el("wb-100").disabled = isVideo;
  if (isVideo && state.zoom) {
    resetZoomState();
    el("wb-fit").setAttribute("aria-pressed", "true");
    el("wb-100").setAttribute("aria-pressed", "false");
  }

  frame.classList.toggle("is-zoomed", !isVideo && state.zoom);
  frame.classList.toggle("is-dropped", photo.decision === "drop");

  if (isVideo) {
    stopLiveVideo();
    image.dataset.photo = String(photo.id);
    image.dataset.zoom = "false";
    image.style.transform = "";
    image.hidden = true;
    image.classList.remove("is-zoomed", "is-nav-next", "is-nav-prev");
    const pill = el("wb-zoom-pill");
    if (pill) pill.hidden = true;

    const controls = el("wb-video-controls");
    const badge = el("wb-video-badge");
    if (controls) controls.hidden = false;
    if (badge) {
      const dur = formatDuration(photo.duration_ms);
      badge.textContent = dur ? `VIDEO · ${dur}` : "VIDEO";
    }
    syncMediaMuteUI();

    const key = String(photo.id);
    if (video && (photoChanged || video.dataset.photo !== key)) {
      state.mediaToken += 1;
      abortPendingCompat();
      video.dataset.photo = key;
      video.dataset.compatTried = "";
      video.dataset.failed = "";
      const fallback = el("wb-video-fallback");
      if (fallback) fallback.hidden = true;
      video.muted = state.mediaMuted;
      video.loop = true;
      if (state.pendingSeekMs !== null && state.pendingSeekMs !== undefined) {
        video.dataset.pendingSeekMs = String(Math.round(Number(state.pendingSeekMs)));
      } else {
        delete video.dataset.pendingSeekMs;
        delete video.dataset.seekedMs;
      }
      video.src = `/video/${photo.id}`;
      video.hidden = false;
      if (video.readyState >= 1) applyPendingVideoSeek(video);
      if (video.readyState >= 1) syncVideoTrimLoop(video);
      const playPromise = video.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(() => {
          // 浏览器策略阻止有声自动播放时回退静音播一次
          if (!video.muted && video.dataset.photo === key) {
            video.muted = true;
            video.play().catch(() => {});
          }
        });
      }
      syncDarkroomVideoPlayUI();
    } else if (video) {
      video.hidden = false;
      if (state.pendingSeekMs !== null && state.pendingSeekMs !== undefined) {
        video.dataset.pendingSeekMs = String(Math.round(Number(state.pendingSeekMs)));
        if (video.readyState >= 1) applyPendingVideoSeek(video);
      }
      syncVideoTrimLoop(video);
      syncDarkroomVideoPlayUI();
    }
    renderVideoTrimBar(photo);
    recordDisplayedPhoto();
    return;
  }

  stopDarkroomVideo();
  const source = state.zoom ? `/full/${photo.id}` : `/thumbs/${photo.id}?size=${STAGE_SIZE}`;
  if (photoChanged || image.dataset.zoom !== String(state.zoom)) {
    image.src = source;
    image.dataset.photo = String(photo.id);
    image.dataset.zoom = String(state.zoom);
  }
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (photoChanged && !state.zoom && nav && nav.dir && !reduced) {
    image.classList.remove("is-nav-next", "is-nav-prev");
    void image.offsetWidth;
    image.classList.add(nav.dir > 0 ? "is-nav-next" : "is-nav-prev");
  } else if (state.zoom) {
    image.classList.remove("is-nav-next", "is-nav-prev");
  }
  image.alt = photo.path;
  image.classList.toggle("is-zoomed", state.zoom);
  if (photoChanged) {
    state.zoomPan = { x: 0, y: 0 };
  }
  applyZoomTransforms();
  syncLivePhoto(photo, photoChanged);
  recordDisplayedPhoto();
}

function syncLivePhoto(photo, photoChanged) {
  const video = el("wb-live-video");
  const image = el("wb-img-b");
  const controls = el("wb-live-controls");
  const badge = el("wb-live-badge");
  const muteBtn = el("wb-live-mute");
  const fallback = el("wb-live-fallback");
  if (!video || !image || !badge || !fallback) return;

  if (!photo || !photo.has_live) {
    stopLiveVideo();
    if (video.dataset.photo) {
      state.mediaToken += 1;
      abortPendingCompat();
      video.removeAttribute("src");
      video.dataset.photo = "";
      video.dataset.compatTried = "";
      video.dataset.compatReady = "";
      video.dataset.failed = "";
      video.load();
    }
    return;
  }

  if (controls) controls.hidden = state.zoom;
  badge.hidden = state.zoom;
  if (muteBtn) muteBtn.hidden = state.zoom;
  syncMediaMuteUI();
  if (state.zoom) {
    clearLiveHoverTimer();
    state.liveHovering = false;
    state.liveHolding = false;
    try {
      video.pause();
    } catch {
      // 忽略暂停异常
    }
    video.hidden = true;
    image.hidden = false;
    fallback.hidden = true;
    return;
  }

  const key = String(photo.id);
  const failedSame = video.dataset.photo === key && video.dataset.failed === "1";
  if (failedSame) {
    video.hidden = true;
    image.hidden = false;
    fallback.hidden = false;
    return;
  }

  fallback.hidden = true;
  if (photoChanged || video.dataset.photo !== key) {
    state.mediaToken += 1;
    abortPendingCompat();
    clearLiveHoverTimer();
    state.liveHovering = false;
    state.liveHolding = false;
    video.dataset.photo = key;
    video.dataset.compatTried = "";
    video.dataset.compatReady = "";
    video.dataset.failed = "";
    video.muted = state.mediaMuted;
    video.src = `/live/${photo.id}`;
    video.currentTime = 0;
    video.hidden = false;
    image.hidden = true;
    const playPromise = video.play();
    if (playPromise && typeof playPromise.catch === "function") {
      playPromise.catch(() => {
        if (video.dataset.photo !== key || video.dataset.failed === "1") return;
        if (!video.muted) {
          video.muted = true;
          const retry = video.play();
          if (retry && typeof retry.catch === "function") {
            retry.catch(() => {
              if (video.dataset.photo === key && video.dataset.failed !== "1") {
                video.hidden = true;
                image.hidden = false;
              }
            });
          }
          return;
        }
        // 自动播放受策略限制时保持静态图，不视为解码失败
        video.hidden = true;
        image.hidden = false;
      });
    }
  }
}

function playLiveMotion() {
  const photo = focusedPhoto();
  const video = el("wb-live-video");
  const image = el("wb-img-b");
  const fallback = el("wb-live-fallback");
  if (!photo || !photo.has_live || !video || !image || !fallback) return;
  if (state.zoom) setZoom(false);
  const key = String(photo.id);
  if (video.dataset.photo === key && video.dataset.failed === "1") {
    fallback.hidden = false;
    return;
  }
  fallback.hidden = true;
  const targetUrl = video.dataset.compatReady === "1" ? `/live/${photo.id}?compat=1` : `/live/${photo.id}`;
  if (video.dataset.photo !== key || !video.getAttribute("src")) {
    video.dataset.photo = key;
    video.src = targetUrl;
  }
  video.muted = state.mediaMuted;
  video.hidden = false;
  image.hidden = true;
  try {
    video.currentTime = 0;
  } catch {
    // 元数据尚未加载完成时跳过 seek
  }
  const playPromise = video.play();
  if (playPromise && typeof playPromise.catch === "function") {
    playPromise.catch(() => {
      if (video.dataset.photo === key && video.dataset.failed !== "1") {
        video.hidden = true;
        image.hidden = false;
      }
    });
  }
}

function replayLivePhoto() {
  playLiveMotion();
}

function renderGroupDots(group, photo) {
  const container = el("wb-group-dots");
  if (!container) return;
  if (!group || group.size <= 1) {
    container.hidden = true;
    container.textContent = "";
    return;
  }
  container.hidden = false;
  const ordered = sortedGroupPhotos(group);
  const currentIdx = Math.max(0, ordered.findIndex((p) => p.id === photo.id));
  if (group.size > 20) {
    const pill = document.createElement("span");
    pill.className = "wb-group-dots-pill tabular";
    pill.textContent = `${currentIdx + 1} / ${group.size}`;
    container.replaceChildren(pill);
    return;
  }
  container.replaceChildren(...ordered.map((entry, idx) => {
    const origIdx = group.photos.findIndex((p) => p.id === entry.id);
    const dot = document.createElement("button");
    dot.type = "button";
    dot.className = "wb-group-dot";
    const isCurrent = entry.id === photo.id;
    const isDrop = entry.decision === "drop";
    const isLock = entry.marks.includes("lock");
    dot.classList.toggle("is-current", isCurrent);
    dot.classList.toggle("is-drop", isDrop);
    dot.classList.toggle("is-lock", isLock);
    dot.setAttribute("aria-current", String(isCurrent));
    const stateNote = isDrop ? " · 已标不要" : isLock ? " · 已保护" : "";
    const label = `第 ${idx + 1} / ${group.size} 张${stateNote} · ${shortName(entry.path)}`;
    dot.setAttribute("aria-label", label);
    dot.title = label;
    dot.addEventListener("click", () => {
      if (idx === currentIdx) return;
      state.pendingNav = { dir: idx > currentIdx ? 1 : -1, crossedGroup: false };
      state.focus = { groupId: group.id, index: origIdx >= 0 ? origIdx : idx };
      renderWorkbench();
      updateFocusRing();
      recordFocus();
    });
    return dot;
  }));
}

function centerFrame(frame) {
  frame.scrollLeft = Math.max((frame.scrollWidth - frame.clientWidth) / 2, 0);
  frame.scrollTop = Math.max((frame.scrollHeight - frame.clientHeight) / 2, 0);
}

const queueObserver = typeof IntersectionObserver !== "undefined"
  ? new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const img = entry.target;
        if (img.dataset.thumb && !img.getAttribute("src")) img.src = img.dataset.thumb;
        queueObserver.unobserve(img);
      }
    },
    { root: el("wb-queue"), rootMargin: "200px 0px" },
  )
  : null;

function queueStatusParts(group) {
  const viewed = group.photos.filter((p) => wasViewed(p.id)).length;
  const dropped = group.photos.filter((p) => p.decision === "drop").length;
  const locked = group.photos.filter((p) => p.marks.includes("lock")).length;
  const done = reviewOf(group.id) === "done";
  const parts = [];
  if (done) parts.push({ text: "已看完", cls: "is-done" });
  else if (viewed > 0) parts.push({ text: `已看 ${viewed}/${group.size}`, cls: "" });
  else parts.push({ text: "未看", cls: "" });
  if (dropped > 0) parts.push({ text: `不要 ${dropped}`, cls: "is-drop" });
  if (locked > 0) parts.push({ text: `保护 ${locked}`, cls: "is-lock" });
  return parts;
}

function updateQueueItemStatus(group, ref) {
  const parts = queueStatusParts(group);
  ref.status.replaceChildren(...parts.map((part) => {
    const span = document.createElement("span");
    if (part.cls) span.className = part.cls;
    span.textContent = part.text;
    return span;
  }));
}

function renderQueue(visible, currentGroup) {
  const list = el("wb-queue-list");
  const key = visible.map((g) => g.id).join(",");
  if (list.dataset.groups !== key) {
    list.dataset.groups = key;
    queueEls.clear();
    if (queueObserver) queueObserver.disconnect();
    list.replaceChildren(...visible.map((group) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "queue-item";
      item.dataset.cluster = group.id;

      const thumb = document.createElement("img");
      thumb.className = "queue-thumb";
      thumb.alt = "";
      thumb.loading = "lazy";
      deferThumb(thumb, thumbUrl(group.photos[0].id, GRID_SIZE), state.queueOpen && !queueObserver);
      if (queueObserver) queueObserver.observe(thumb);

      const meta = document.createElement("div");
      meta.className = "queue-meta";
      const title = document.createElement("div");
      title.className = "queue-title";
      const time = document.createElement("span");
      time.textContent = group.started_at ? group.started_at.slice(5, 16).replace("T", " ") : "未记录时间";
      const count = document.createElement("span");
      count.className = "queue-count";
      count.textContent = group.size > 1 ? `${group.size}张` : "单张";
      title.append(time, count);

      const status = document.createElement("div");
      status.className = "queue-status";
      meta.append(title, status);
      item.append(thumb, meta);

      item.addEventListener("click", () => {
        const ordered = state.activeView === "review" ? sortedGroupPhotos(group) : group.photos;
        const firstPhoto = ordered[0];
        const firstIdx = firstPhoto ? group.photos.findIndex((p) => p.id === firstPhoto.id) : 0;
        state.focus = { groupId: group.id, index: firstIdx >= 0 ? firstIdx : 0 };
        renderWorkbench();
        updateFocusRing();
        recordFocus();
      });

      const ref = { item, status };
      queueEls.set(group.id, ref);
      updateQueueItemStatus(group, ref);
      return item;
    }));
  }
  const switchedGroup = list.dataset.current !== String(currentGroup.id);
  list.dataset.current = String(currentGroup.id);
  let activeItem = null;
  for (const group of visible) {
    const ref = queueEls.get(group.id);
    if (!ref) continue;
    const isCurrent = group.id === currentGroup.id;
    ref.item.classList.toggle("is-current", isCurrent);
    ref.item.setAttribute("aria-current", String(isCurrent));
    updateQueueItemStatus(group, ref);
    if (isCurrent) activeItem = ref.item;
  }
  if (state.queueOpen && activeItem && switchedGroup) {
    activeItem.scrollIntoView({ block: "nearest" });
  }
}

function renderStrip(visible, currentGroup, photo) {
  const strip = el("wb-strip");
  const pos = visible.findIndex((entry) => entry.id === currentGroup.id);
  const start = Math.max(0, pos - STRIP_RADIUS);
  const end = Math.min(visible.length, pos + STRIP_RADIUS + 1);
  const slice = pos < 0 ? [currentGroup] : visible.slice(start, end);
  const windowKey = `${state.compareSort}|` + slice.map((g) => `${g.id}:${sortedGroupPhotos(g).map((p) => p.id).join(".")}`).join("|");

  const replacedMembers = strip.dataset.members !== windowKey;
  let oldAnchorLeft = null;
  if (replacedMembers && state.stripInitialized) {
    const oldAnchor = strip.querySelector(`.strip-group[data-cluster="${currentGroup.id}"]`);
    if (oldAnchor) {
      oldAnchorLeft = oldAnchor.getBoundingClientRect().left - strip.getBoundingClientRect().left;
    }
  }

  if (replacedMembers) {
    strip.dataset.members = windowKey;
    strip.replaceChildren(...slice.map((group, gi) => {
      const box = document.createElement("div");
      box.className = "strip-group";
      box.dataset.cluster = group.id;

      const head = document.createElement("div");
      head.className = "strip-group-head";
      const label = document.createElement("span");
      label.className = "strip-group-label";
      const groupNum = (pos < 0 ? 0 : start) + gi + 1;
      label.textContent = group.started_at
        ? `${group.started_at.slice(11, 16)} · ${group.size}张`
        : `#${groupNum} · ${group.size}张`;
      const stat = document.createElement("span");
      stat.className = "strip-group-stat";
      head.append(label, stat);

      const items = document.createElement("div");
      items.className = "strip-group-items";
      const ordered = sortedGroupPhotos(group);
      for (let orderedIdx = 0; orderedIdx < ordered.length; orderedIdx++) {
        const entry = ordered[orderedIdx];
        const origIndex = group.photos.findIndex((p) => p.id === entry.id);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "strip-item";
        button.dataset.photo = entry.id;
        button.setAttribute("aria-label", shortName(entry.path));
        const thumb = document.createElement("img");
        thumb.alt = "";
        thumb.loading = "lazy";
        const flags = document.createElement("span");
        flags.className = "strip-flags";
        button.append(thumb, flags);
        if (isVideoPhoto(entry)) {
          button.classList.add("is-video");
          const placeholder = document.createElement("span");
          placeholder.className = "strip-video-placeholder";
          placeholder.hidden = true;
          placeholder.innerHTML = `<svg aria-hidden="true"><use href="#icon-film"/></svg>`;
          thumb.addEventListener("error", () => {
            thumb.hidden = true;
            placeholder.hidden = false;
          });
          button.append(placeholder);
          const vbadge = document.createElement("span");
          vbadge.className = "strip-video-badge";
          vbadge.textContent = formatDuration(entry.duration_ms) || "▶";
          button.append(vbadge);
        }
        thumb.src = `/thumbs/${entry.id}?size=${STRIP_SIZE}`;
        button.addEventListener("click", () => {
          const prevGroupId = state.focus?.groupId;
          const prevPhoto = focusedPhoto();
          const prevOrderedIdx = prevPhoto ? ordered.findIndex((p) => p.id === prevPhoto.id) : 0;
          const crossedGroup = prevGroupId !== group.id;
          let dir = 0;
          if (!crossedGroup) {
            dir = orderedIdx > prevOrderedIdx ? 1 : orderedIdx < prevOrderedIdx ? -1 : 0;
            if (isCompareActive(group) && state.compareSlots.length > 0) {
              const existingSlot = state.compareSlots.indexOf(entry.id);
              if (existingSlot >= 0) {
                state.compareFocusedSlot = existingSlot;
              } else {
                state.compareSlots[state.compareFocusedSlot] = entry.id;
                state.compareManualSwapId = entry.id;
              }
            }
          } else {
            const listNow = reviewGroups();
            const fromPos = listNow.findIndex((g) => g.id === prevGroupId);
            const toPos = listNow.findIndex((g) => g.id === group.id);
            dir = toPos >= fromPos ? 1 : -1;
            state.pendingComparePreferId = entry.id;
          }
          state.pendingNav = { dir, crossedGroup };
          state.focus = { groupId: group.id, index: origIndex >= 0 ? origIndex : orderedIdx };
          renderWorkbench();
          updateFocusRing();
          recordFocus();
        });
        items.append(button);
      }
      box.append(head, items);
      return box;
    }));
  }

  let current = null;
  const currentSliceIdx = Math.max(0, slice.findIndex((g) => g.id === currentGroup.id));
  for (let gi = 0; gi < slice.length; gi++) {
    const group = slice[gi];
    const box = strip.children[gi];
    const isCurrentGroup = group.id === currentGroup.id;
    box.classList.toggle("is-current-group", isCurrentGroup);
    box.dataset.dist = String(Math.min(3, Math.abs(gi - currentSliceIdx)));
    const label = box.querySelector(".strip-group-label");
    if (label) {
      const groupNum = (pos < 0 ? 0 : start) + gi + 1;
      label.textContent = group.started_at
        ? `${group.started_at.slice(11, 16)} · ${group.size}张`
        : `#${groupNum} · ${group.size}张`;
    }
    const stat = box.querySelector(".strip-group-stat");
    const dropped = group.photos.filter((p) => p.decision === "drop").length;
    const done = reviewOf(group.id) === "done";
    if (dropped > 0) {
      stat.className = "strip-group-stat strip-group-drop";
      stat.textContent = `· 丢${dropped}`;
    } else if (done) {
      stat.className = "strip-group-stat strip-group-done";
      stat.textContent = "· ✓";
    } else {
      stat.className = "strip-group-stat";
      stat.textContent = "";
    }
    const buttons = box.querySelectorAll(".strip-item");
    const ordered = sortedGroupPhotos(group);
    ordered.forEach((entry, index) => {
      const button = buttons[index];
      if (!button) return;
      const active = isCurrentGroup && entry.id === photo.id;
      if (active) current = button;
      button.classList.toggle("is-current", active);
      button.setAttribute("aria-current", String(active));
      button.classList.toggle("is-drop", entry.decision === "drop");
      button.classList.toggle("is-lock", entry.marks.includes("lock"));
      button.classList.toggle("is-star", entry.marks.includes("star"));
      const flagsEl = button.querySelector(".strip-flags");
      if (flagsEl) {
        flagsEl.textContent = [
          entry.decision === "drop" ? "✕" : "",
          entry.marks.includes("star") ? "★" : "",
          entry.marks.includes("lock") ? "🔒" : "",
        ].join("");
      }
    });
  }
  if (!current) return;

  if (replacedMembers && oldAnchorLeft !== null) {
    const newAnchor = strip.querySelector(`.strip-group[data-cluster="${currentGroup.id}"]`);
    if (newAnchor) {
      const newAnchorLeft = newAnchor.getBoundingClientRect().left - strip.getBoundingClientRect().left;
      strip.scrollLeft += newAnchorLeft - oldAnchorLeft;
    }
  }

  const bounds = strip.getBoundingClientRect();
  const card = current.getBoundingClientRect();
  const delta = (card.left + card.width / 2) - (bounds.left + bounds.width / 2);
  const maxScroll = Math.max(0, strip.scrollWidth - strip.clientWidth);
  const targetLeft = Math.max(0, Math.min(maxScroll, strip.scrollLeft + delta));
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const canSmooth = state.stripInitialized && !reduced && (!replacedMembers || oldAnchorLeft !== null);
  if (Math.abs(targetLeft - strip.scrollLeft) > 2) {
    strip.scrollTo({ left: targetLeft, behavior: canSmooth ? "smooth" : "instant" });
  }
  state.stripInitialized = true;
}

function renderWorkbenchCounts(group) {
  const dropped = group.photos.filter((p) => p.decision === "drop").length;
  const kept = group.size - dropped;
  const status = reviewOf(group.id);
  if (group.size > 1) {
    el("wb-counts").textContent = `本组 ${group.size} 张 · 留 ${kept} / 不要 ${dropped}`;
  } else {
    const photo = group.photos[0];
    const stateLabel = photo && photo.decision === "drop"
      ? "已标不要"
      : photo && photo.marks.includes("lock")
        ? "已保护"
        : "保留";
    el("wb-counts").textContent = `单张 · ${stateLabel}`;
  }
  el("wb-counts").dataset.reviewed = String(status === "done");
}

function renderGroupFeedback(group) {
  const panel = el("wb-feedback");
  const current = document.activeElement?.dataset.feedback;
  panel.replaceChildren(...Object.entries(GROUP_FEEDBACK).map(([kind, label]) => {
    const active = group.feedback.includes(kind);
    const stale = group.feedback_stale.includes(kind);
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.feedback = kind;
    button.textContent = label;
    button.setAttribute("aria-pressed", String(active || stale));
    button.classList.toggle("is-stale", stale);
    button.disabled = kind === "mismerge" && group.size < 2;
    if (stale) button.title = "旧反馈已失效，点击确认当前分组";
    button.onclick = async () => {
      button.disabled = true;
      const route = `/api/groups/${group.id}/feedback`;
      try {
        await (active ? api(`${route}?kind=${kind}`, { method: "DELETE" }) : api(route, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind }),
        }));
        await refresh();
      } catch (error) {
        showRequestError(error);
        button.disabled = false;
      }
    };
    return button;
  }));
  if (current) panel.querySelector(`[data-feedback="${current}"]`)?.focus();
}

function renderInfoPanel(photo) {
  const panel = el("wb-info-panel");
  panel.hidden = !state.info;
  const feedback = el("wb-feedback");
  feedback.hidden = !CALIBRATE;
  const list = el("wb-signals");
  const note = el("wb-note");
  if (!state.info) return;
  if (CALIBRATE) renderGroupFeedback(focusedGroup());

  const body = el("wb-info-body");
  body.textContent = "";

  const resText = photo.width && photo.height ? `${photo.width} × ${photo.height}` : "—";
  const mpText = photo.width && photo.height
    ? `${((photo.width * photo.height) / 1e6).toFixed(1)} MP`
    : "—";
  const timeShort = photo.taken_local ? photo.taken_local.slice(11, 19) : "—";
  const dateShort = photo.taken_local ? photo.taken_local.slice(0, 10) : "未记录";
  const deviceText = shortDevice(photo.device_key);

  const specsWrap = document.createElement("div");
  const specsTitle = document.createElement("div");
  specsTitle.className = "exif-section-title";
  specsTitle.textContent = "拍摄参数";
  const exifGrid = document.createElement("div");
  exifGrid.className = "exif-grid";
  for (const [label, value] of [
    ["分辨率", resText],
    ["像素", mpText],
    ["拍摄时刻", timeShort],
    ["日期", dateShort],
  ]) {
    const cell = document.createElement("div");
    cell.className = "exif-cell";
    const lbl = document.createElement("div");
    lbl.className = "exif-label";
    lbl.textContent = label;
    const val = document.createElement("div");
    val.className = "exif-val";
    val.textContent = value;
    val.title = value;
    cell.append(lbl, val);
    exifGrid.append(cell);
  }
  specsWrap.append(specsTitle, exifGrid);

  const fileWrap = document.createElement("div");
  const fileTitle = document.createElement("div");
  fileTitle.className = "exif-section-title";
  fileTitle.textContent = "设备与文件";
  const kvList = document.createElement("div");
  kvList.className = "info-kv-list";
  const kvItems = [
    ["文件名", shortName(photo.path), false],
    ["设备", deviceText, false],
    ["拍摄时间", formatTime(photo.taken_local), false],
  ];
  if (isVideoPhoto(photo) && photo.duration_ms !== null && photo.duration_ms !== undefined) {
    kvItems.push(["时长", formatDuration(photo.duration_ms), false]);
  }
  if (CALIBRATE || photo.taken_offset) {
    kvItems.push(["时区", zoneLabel(photo.taken_offset), false]);
  }
  kvItems.push(["路径", photo.path, true]);
  for (const [k, v, isPath] of kvItems) {
    const row = document.createElement("div");
    row.className = "info-kv";
    const keyEl = document.createElement("span");
    keyEl.className = "info-kv-key";
    keyEl.textContent = k;
    const valEl = document.createElement("span");
    valEl.className = isPath ? "info-kv-val is-path" : "info-kv-val";
    valEl.textContent = v;
    valEl.title = v;
    row.append(keyEl, valEl);
    kvList.append(row);
  }
  const placeWrap = document.createElement("div");
  placeWrap.className = "wb-place-section";
  const placeTitle = document.createElement("div");
  placeTitle.className = "exif-section-title";
  placeTitle.textContent = "场地";

  const placeDisplay = document.createElement("div");
  placeDisplay.id = "wb-place-display";
  placeDisplay.className = "wb-place-display";

  const placeForm = document.createElement("form");
  placeForm.id = "wb-place-form";
  placeForm.className = "wb-place-form";
  placeForm.hidden = true;

  const placeInput = document.createElement("input");
  placeInput.type = "text";
  placeInput.id = "wb-place-input";
  placeInput.className = "wb-place-input";
  placeInput.placeholder = "输入场地名（留空可清除）";
  placeInput.value = photo.place_name || "";

  const placeSave = document.createElement("button");
  placeSave.type = "submit";
  placeSave.id = "wb-place-save";
  placeSave.className = "primary wb-place-save-btn";
  placeSave.textContent = "保存";

  const placeCancel = document.createElement("button");
  placeCancel.type = "button";
  placeCancel.id = "wb-place-cancel";
  placeCancel.className = "ghost-btn wb-place-cancel-btn";
  placeCancel.textContent = "取消";

  placeForm.append(placeInput, placeSave, placeCancel);

  const openPlaceEditor = () => {
    placeDisplay.hidden = true;
    placeForm.hidden = false;
    placeInput.value = photo.place_name || "";
    placeInput.focus();
    placeInput.select();
  };
  const closePlaceEditor = () => {
    placeForm.hidden = true;
    placeDisplay.hidden = false;
  };

  if (photo.place_name) {
    const nameEl = document.createElement("span");
    nameEl.id = "wb-place-name";
    nameEl.className = "wb-place-name";
    nameEl.textContent = photo.place_name;
    const srcEl = document.createElement("span");
    srcEl.id = "wb-place-source";
    srcEl.className = "wb-place-source";
    srcEl.textContent = PLACE_SOURCE_LABELS[photo.place_source] || photo.place_source || "";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.id = "wb-place-edit-btn";
    editBtn.className = "ghost-btn wb-place-edit-btn";
    editBtn.textContent = "编辑";
    editBtn.addEventListener("click", openPlaceEditor);
    placeDisplay.append(nameEl, srcEl, editBtn);
  } else {
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "wb-place-edit-btn";
    addBtn.className = "ghost-btn wb-place-add-btn";
    addBtn.textContent = "添加场地";
    addBtn.addEventListener("click", openPlaceEditor);
    placeDisplay.append(addBtn);
  }

  placeCancel.addEventListener("click", closePlaceEditor);
  placeInput.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closePlaceEditor();
    }
  });
  placeForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const nextName = placeInput.value.trim();
    placeSave.disabled = true;
    try {
      const resp = await api(`/api/photos/${photo.id}/place`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ place_name: nextName }),
      });
      photo.place_name = resp && resp.place ? resp.place.place_name : null;
      photo.place_source = resp && resp.place ? resp.place.source : null;
      renderInfoPanel(photo);
      showHud(photo.place_name ? `场地已更新：${photo.place_name}` : "已清除手工场地", "lock");
    } catch (error) {
      note.hidden = false;
      note.textContent = error.message || "保存场地失败";
      placeSave.disabled = false;
    }
  });

  placeWrap.append(placeTitle, placeDisplay, placeForm);
  fileWrap.append(fileTitle, kvList);
  body.append(specsWrap, placeWrap, fileWrap);

  list.hidden = !CALIBRATE;
  list.textContent = "";
  if (!CALIBRATE) {
    note.hidden = true;
    return;
  }
  const signals = state.session && state.session.signals;
  if (!signals) {
    note.hidden = false;
    note.textContent = "还没算过信号：先跑 cull rate";
    return;
  }
  note.hidden = true;
  for (const flag of photo.signals) list.append(signalRow(photo, flag));
}

function signalRow(photo, flag) {
  const item = document.createElement("li");
  item.className = "signal";
  item.dataset.signal = flag.signal;
  const label = SIGNAL_LABELS[flag.signal] || { icon: "•", name: flag.signal };

  const top = document.createElement("div");
  top.className = "signal-top";
  const icon = document.createElement("span");
  icon.className = "icon";
  icon.textContent = label.icon;
  icon.title = flag.tag;
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = label.name;
  const value = document.createElement("span");
  value.className = "value";
  value.textContent = flag.signal === "sharpness"
    ? flag.value.toFixed(1) : `${flag.value.toFixed(1)}%`;
  top.append(icon, name, value);
  if (CALIBRATE && state.diagnostic) {
    const votes = document.createElement("span");
    votes.className = "signal-votes";
    votes.append(
      voteButton(photo, flag, "agree", "✓", "同意", false),
      voteButton(photo, flag, "disagree", "✗", "不同意", true),
    );
    top.append(votes);
  }

  const track = document.createElement("div");
  track.className = "meter-track";
  const fill = document.createElement("div");
  fill.className = "meter-fill";
  const pct = flag.signal === "sharpness"
    ? Math.max(8, Math.min(100, (flag.value / 1000) * 100))
    : Math.max(8, Math.min(100, flag.value));
  fill.style.width = `${pct.toFixed(1)}%`;
  track.append(fill);

  item.append(top, track);
  return item;
}

function voteButton(photo, flag, verdict, symbol, label, deny) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = symbol;
  button.dataset.verdict = verdict;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-pressed", String(flag.verdict === verdict));
  if (deny) button.classList.add("deny");
  button.addEventListener("click", () => setVerdict(photo, flag, verdict));
  return button;
}

async function setVerdict(photo, flag, verdict) {
  showStatus("");
  try {
    if (flag.verdict === verdict) {
      await api(`/api/signals/${photo.id}/verdict?signal=${flag.signal}`, { method: "DELETE" });
    } else {
      await api(`/api/signals/${photo.id}/verdict`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ signal: flag.signal, verdict }),
      });
    }
  } catch (error) {
    showRequestError(error);
  }
  await refresh();
}

// ------------------------------------------------------------------ 日期侧栏

function renderSidebar() {
  const list = el("day-list");
  list.textContent = "";
  if (state.searchResult) return;
  for (const [day, entries] of groupsByDay()) {
    const row = document.createElement("li");
    const item = document.createElement("button");
    item.type = "button";
    item.className = "day-link";
    const name = document.createElement("span");
    name.className = "day-name";
    name.textContent = dayLabel(day);
    const stat = document.createElement("span");
    stat.className = "day-stat";
    stat.textContent = dayStats(entries);
    item.append(name, stat);
    item.addEventListener("click", () => scrollToDay(day));
    row.append(item);
    list.append(row);
    const ref = dayEls.get(day);
    if (ref) ref.link = item;
  }
}

function updateDayStats() {
  for (const [day, entries] of groupsByDay()) {
    const ref = dayEls.get(day);
    if (!ref) continue;
    const text = dayStats(entries);
    const linkStat = ref.link && ref.link.querySelector(".day-stat");
    if (linkStat) linkStat.textContent = text;
    const headerStat = ref.section.querySelector("h2 .day-stat");
    if (headerStat) headerStat.textContent = text;
  }
}

function scrollToDay(day) {
  const ref = dayEls.get(day);
  if (ref) ref.section.scrollIntoView({ block: "start" });
}

let scrollScheduled = false;
function updateActiveDay() {
  if (state.activeView !== "grid") return;
  const header = document.querySelector("#grid-view .view-head");
  const toastBottom = toastStack ? toastStack.getBoundingClientRect().bottom : 0;
  const top = Math.max(toastBottom, header ? header.getBoundingClientRect().bottom : 0);
  let active = null;
  for (const [day, ref] of dayEls) {
    const rect = ref.section.getBoundingClientRect();
    if (rect.top <= top && rect.bottom > top) {
      active = day;
      break;
    }
  }
  if (active === null) {
    for (const [day, ref] of dayEls) {
      if (ref.section.getBoundingClientRect().bottom > top) {
        active = day;
        break;
      }
    }
  }
  for (const [day, ref] of dayEls) {
    if (ref.link) ref.link.classList.toggle("active", day === active);
  }
}

window.addEventListener(
  "scroll",
  () => {
    if (scrollScheduled) return;
    scrollScheduled = true;
    requestAnimationFrame(() => {
      scrollScheduled = false;
      updateActiveDay();
    });
  },
  { passive: true },
);

// ------------------------------------------------------------------ 标记操作

function showStatus(message) {
  el("status").textContent = message;
  el("status").hidden = !message;
}

function showRequestError(error) {
  showStatus(error.message);
  if (error.status !== 409) console.error(error);
}

async function togglePhotoMark(photo, kind, group) {
  showStatus("");
  const turningOn = !photo.marks.includes(kind);
  try {
    if (!turningOn) {
      await api(`/api/marks/${photo.id}?kind=${kind}`, { method: "DELETE" });
    } else {
      await api("/api/marks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ photo_id: photo.id, kind }),
      });
    }
    record("mark", {
      clusterId: group ? group.id : null,
      photoId: photo.id,
      payload: { kind, on: turningOn },
    });
    if (state.activeView === "review") {
      if (kind === "lock") showHud(turningOn ? "已保护" : "已取消保护", turningOn ? "lock" : "muted");
      else if (kind === "star") showHud(turningOn ? "已加星标" : "已取消星标", turningOn ? "lock" : "muted");
    }
  } catch (error) {
    showRequestError(error);
  }
  await refresh();
}

async function toggleFocusedMark(kind) {
  const group = focusedGroup();
  const photo = focusedPhoto();
  if (photo) await togglePhotoMark(photo, kind, group);
}

async function setPhotoDrop(group, photo, drop) {
  showStatus("");
  try {
    if (drop) {
      await api("/api/decisions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ photo_id: photo.id, action: "drop" }),
      });
    } else {
      await api(`/api/decisions/${photo.id}`, { method: "DELETE" });
    }
  } catch (error) {
    showRequestError(error);
    await refresh();
    return false;
  }
  record("mark", {
    clusterId: group.id,
    photoId: photo.id,
    payload: { kind: "drop", on: drop },
  });
  photo.decision = drop ? "drop" : null;
  group.decided = group.photos.filter((p) => p.decision !== null || p.marks.length).length;
  const ref = clusterEls.get(group.id);
  if (ref) {
    const item = ref.photos.get(photo.id);
    if (item) {
      item.box.checked = drop;
      item.card.classList.toggle("dropped", drop);
      if (item.corners) renderPhotoCorners(item.corners, photo);
    }
    ref.counter.textContent = `已标 ${group.decided}/${group.size}`;
  }
  if (state.activeView === "review") {
    const dropKey = (state.shortcuts.drop || "x").toUpperCase();
    showHud(drop ? `已标不要 · ${dropKey}` : "已恢复保留", drop ? "drop" : "done");
  }
  renderProgress();
  updateDayStats();
  updateFocusRing();
  renderWorkbench();
  if (state.onlyUndone || state.onlyStarred) await refresh();
  return true;
}

async function toggleClusterDone(group, isDone) {
  showStatus("");
  try {
    if (isDone) {
      await api(`/api/groups/${group.id}/review`, { method: "DELETE" });
    } else {
      await api(`/api/groups/${group.id}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "done" }),
      });
    }
  } catch (error) {
    showRequestError(error);
  }
  await refresh();
}

async function markDayDone(day, unviewedGroups) {
  showStatus("");
  try {
    for (const group of unviewedGroups) {
      await api(`/api/groups/${group.id}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "done" }),
      });
    }
    showStatus(`已将 ${dayLabel(day)} 共 ${unviewedGroups.length} 组标为已看`);
  } catch (error) {
    showRequestError(error);
  }
  await refresh();
}

async function markWholeCluster(group) {
  showStatus("");
  try {
    const response = await api("/api/decisions/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ group_id: group.id }),
    });
    record("mark", {
      clusterId: group.id,
      payload: {
        kind: "drop",
        on: true,
        scope: "batch",
        batch_id: response.batch.id,
        requested: response.batch.requested,
        applied: response.batch.applied,
        skipped_locked: response.batch.skipped_locked,
        skipped_already: response.batch.skipped_already,
      },
    });
    state.batch = response.batch;
    showBatchBar();
  } catch (error) {
    showRequestError(error);
  }
  await refresh();
}

function showBatchBar() {
  const batch = state.batch;
  const bar = el("batch-bar");
  if (!batch) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  const skipped = [];
  if (batch.skipped_locked) skipped.push(`已跳过 ${batch.skipped_locked} 张受保护照片`);
  if (batch.skipped_already) skipped.push(`${batch.skipped_already} 张原本已标不要`);
  el("batch-text").textContent =
    `已将 ${batch.applied} 张标为不要` + (skipped.length ? `（${skipped.join(" · ")}）` : "");
}

async function undoSingleBatch() {
  const batch = state.batch;
  if (!batch) return;
  try {
    const response = await api(`/api/decisions/batch/${batch.id}`, { method: "DELETE" });
    record("mark", {
      payload: {
        kind: "drop",
        on: false,
        scope: "batch",
        batch_id: batch.id,
        undone: response.batch.undone,
        kept: response.batch.kept,
      },
    });
    showStatus(
      response.batch.kept > 0
        ? `已撤销 ${response.batch.undone} 张；另外 ${response.batch.kept} 张之后被手动改过，保持原样`
        : `已撤销这一批（${response.batch.undone} 张）`
    );
  } catch (error) {
    showRequestError(error);
  }
  state.batch = null;
  showBatchBar();
  await refresh();
}

async function toggleFocused() {
  const group = focusedGroup();
  const photo = focusedPhoto();
  if (!group || !photo) return;
  const drop = photo.decision !== "drop";
  if (drop && photo.marks.includes("lock")) {
    if (state.activeView === "review") showHud("已保护，无法标不要", "lock");
    return;
  }
  const wasComparing = isCompareActive(group);
  const prevFocusIndex = state.focus ? state.focus.index : 0;
  const listBefore = reviewGroups();
  const posBefore = listBefore.findIndex((g) => g.id === group.id);
  const nextGroupBefore = posBefore >= 0 && posBefore + 1 < listBefore.length ? listBefore[posBefore + 1] : null;

  const ok = await setPhotoDrop(group, photo, drop);
  if (!ok || !drop || state.activeView !== "review") return;

  if (wasComparing) {
    const remainingActive = group.photos.filter((p) => p.decision !== "drop").length;
    if (remainingActive === 0) {
      try {
        await api(`/api/groups/${group.id}/review`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: "done" }),
        });
      } catch {
        // 忽略组复核写入失败，仍继续前进
      }
      if (nextGroupBefore) {
        state.focus = { groupId: nextGroupBefore.id, index: 0 };
        state.pendingNav = { dir: 1, crossedGroup: true };
        state.compareGroupId = null;
        resetZoomState();
      }
      await refresh();
      showPickUndoBar({
        undoKind: "single",
        photoId: photo.id,
        groupId: group.id,
        prevFocusIndex,
        droppedCount: 1,
        advancedGroup: true,
        message: "已淘汰本组最后 1 张",
      });
    }
    return;
  }
  moveFocus(1, { silentBoundary: true });
}

function findPhoto(group, photoId) {
  return group.photos.find((photo) => photo.id === photoId) || null;
}

// ------------------------------------------------------------------ 焦点与键盘

function setFocus(group, index) {
  state.focus = { groupId: group.id, index };
  updateFocusRing();
  if (state.activeView === "review") renderWorkbench();
  recordFocus();
}

function recordFocus() {
  const group = focusedGroup();
  const photo = focusedPhoto();
  if (!group || !photo) return;
  record("focus", { clusterId: group.id, photoId: photo.id });
}

function revealGridPhoto(card) {
  const header = document.querySelector("#grid-view .view-head");
  const toastBottom = toastStack ? toastStack.getBoundingClientRect().bottom : 0;
  const headerBottom = Math.max(toastBottom, header ? header.getBoundingClientRect().bottom : 0);
  const dayTitle = card.closest(".day")?.firstElementChild;
  const top = headerBottom + (dayTitle ? dayTitle.getBoundingClientRect().height : 0);
  const bottom = document.documentElement.clientHeight;
  let rect = card.getBoundingClientRect();
  if (rect.height > bottom - top) rect = card.querySelector("img").getBoundingClientRect();
  const delta = rect.top < top || rect.height > bottom - top
    ? rect.top - top : Math.max(0, rect.bottom - bottom);
  if (delta) window.scrollBy({ top: delta, behavior: "instant" });
}

function updateFocusRing(ensureVisible = false) {
  const group = focusedGroup();
  const photo = focusedPhoto();
  for (const [groupId, ref] of clusterEls) {
    ref.root.classList.toggle("focused", Boolean(group) && groupId === group.id);
    for (const [photoId, item] of ref.photos) {
      const focused = Boolean(photo) && photoId === photo.id;
      item.card.classList.toggle("focused", focused);
      if (focused && ensureVisible && state.activeView === "grid") revealGridPhoto(item.card);
    }
  }
}

function crossCompareGroup(step, { silentBoundary = false } = {}) {
  const group = focusedGroup();
  if (!group) return false;
  const dir = step > 0 ? 1 : -1;
  const list = activeList();
  const position = list.findIndex((entry) => entry.id === group.id);
  const target = position < 0 ? null : list[position + dir];
  if (!target || !target.photos.length) {
    if (!silentBoundary) showHud(dir < 0 ? "已是第一张" : "已是最后一张", "muted");
    return false;
  }
  const targetOrdered = sortedGroupPhotos(target);
  const targetPhoto = dir > 0 ? targetOrdered[0] : targetOrdered[targetOrdered.length - 1];
  const targetOrigIdx = target.photos.findIndex((p) => p.id === targetPhoto.id);
  state.pendingComparePreferId = targetPhoto.id;
  state.focus = { groupId: target.id, index: targetOrigIdx >= 0 ? targetOrigIdx : 0 };
  state.pendingNav = { dir, crossedGroup: true };
  renderWorkbench();
  recordFocus();
  return true;
}

function navigateCompareVertical(step) {
  const group = focusedGroup();
  if (!group || state.activeView !== "review" || !isCompareActive(group)) {
    return moveCluster(step);
  }
  const slots = state.compareSlots;
  const isQuad = slots.length >= 3;
  if (!isQuad) {
    return moveCluster(step);
  }
  const cur = state.compareFocusedSlot;
  if (step > 0) {
    // ArrowDown: 顶行 (0/1) -> 正下方 (2/3)，正下方空则落到另一底行非空槽；已在底行或底行全空则不动
    if (cur < 2) {
      const below = cur + 2;
      if (slots[below] != null) {
        focusCompareSlot(below);
        return true;
      }
      const otherBottom = below === 2 ? 3 : 2;
      if (slots[otherBottom] != null) {
        focusCompareSlot(otherBottom);
        return true;
      }
    }
    return false;
  }
  // ArrowUp: 底行 (2/3) -> 正上方 (0/1)，正上方空则落到另一顶行非空槽；已在顶行或顶行全空则不动
  if (cur >= 2) {
    const above = cur - 2;
    if (slots[above] != null) {
      focusCompareSlot(above);
      return true;
    }
    const otherTop = above === 0 ? 1 : 0;
    if (slots[otherTop] != null) {
      focusCompareSlot(otherTop);
      return true;
    }
  }
  return false;
}

function moveFocus(step, { silentBoundary = false } = {}) {
  const group = focusedGroup();
  if (!group) return false;
  const dir = step > 0 ? 1 : -1;
  if (state.activeView === "review" && isCompareActive(group) && state.compareSlots.length > 0) {
    const slots = state.compareSlots;
    const cur = state.compareFocusedSlot;
    const isQuad = slots.length >= 3;
    if (isQuad) {
      if (dir < 0) {
        // ArrowLeft: 右列 (1/3) 且左槽非空 -> 左槽；否则跨到上一组
        if (cur % 2 === 1 && slots[cur - 1] != null) {
          focusCompareSlot(cur - 1);
          return true;
        }
        return crossCompareGroup(-1, { silentBoundary });
      }
      // ArrowRight: 左列 (0/2) 且右槽非空 -> 右槽；否则跨到下一组
      if (cur % 2 === 0 && slots[cur + 1] != null) {
        focusCompareSlot(cur + 1);
        return true;
      }
      return crossCompareGroup(1, { silentBoundary });
    }
    // 1x2 双图对比模式
    if (dir < 0) {
      if (cur === 1 && slots[0] != null) {
        focusCompareSlot(0);
        return true;
      }
      return crossCompareGroup(-1, { silentBoundary });
    }
    if (cur === 0 && slots[1] != null) {
      focusCompareSlot(1);
      return true;
    }
    return crossCompareGroup(1, { silentBoundary });
  }
  const ordered = state.activeView === "review" ? sortedGroupPhotos(group) : group.photos;
  const currentPhoto = focusedPhoto();
  const curPos = currentPhoto ? ordered.findIndex((p) => p.id === currentPhoto.id) : state.focus.index;
  const nextPos = curPos + step;
  if (nextPos >= 0 && nextPos < ordered.length) {
    const nextPhoto = ordered[nextPos];
    const origIdx = group.photos.findIndex((p) => p.id === nextPhoto.id);
    state.focus.index = origIdx >= 0 ? origIdx : nextPos;
    state.pendingNav = { dir, crossedGroup: false };
    if (state.activeView === "review") renderWorkbench();
    updateFocusRing(true);
    recordFocus();
    return true;
  }
  const list = activeList();
  const position = list.findIndex((entry) => entry.id === group.id);
  const target = position < 0 ? null : list[position + step];
  if (!target || !target.photos.length) {
    if (state.activeView === "review" && !silentBoundary) {
      showHud(step < 0 ? "已是第一张" : "已是最后一张", "muted");
    }
    return false;
  }
  const targetOrdered = state.activeView === "review" ? sortedGroupPhotos(target) : target.photos;
  const targetPhoto = step > 0 ? targetOrdered[0] : targetOrdered[targetOrdered.length - 1];
  const targetOrigIdx = target.photos.findIndex((p) => p.id === targetPhoto.id);
  state.focus = {
    groupId: target.id,
    index: targetOrigIdx >= 0 ? targetOrigIdx : (step > 0 ? 0 : target.photos.length - 1),
  };
  state.pendingNav = { dir, crossedGroup: true };
  if (state.activeView === "review") {
    renderWorkbench();
  } else {
    updateFocusRing(true);
  }
  recordFocus();
  return true;
}

function moveCluster(step, { silentBoundary = false } = {}) {
  const list = activeList();
  if (!list.length) return false;
  const current = state.focus ? list.findIndex((g) => g.id === state.focus.groupId) : -1;
  const next = Math.max(0, Math.min(list.length - 1, current + step));
  const group = list[next];
  if (next === current) {
    if (state.activeView === "review" && !silentBoundary) {
      showHud(step < 0 ? "已是第一组" : "已是最后一组", "muted");
    }
    return false;
  }
  const ordered = state.activeView === "review" ? sortedGroupPhotos(group) : group.photos;
  const firstPhoto = ordered[0];
  const firstIdx = firstPhoto ? group.photos.findIndex((p) => p.id === firstPhoto.id) : 0;
  state.focus = { groupId: group.id, index: firstIdx >= 0 ? firstIdx : 0 };
  state.pendingNav = { dir: step > 0 ? 1 : -1, crossedGroup: true };
  if (state.activeView === "review") renderWorkbench();
  else updateFocusRing(true);
  recordFocus();
  return true;
}

// ------------------------------------------------------------------ 格式化

function formatTime(value) {
  return value ? value.replace("T", " ") : "未记录时间";
}

function shortName(path) {
  if (!path) return "";
  const normalized = String(path).replace(/[\\/]+$/, "");
  if (!normalized) return String(path);
  return normalized.split(/[\\/]/).slice(-1)[0];
}

function shortDevice(key) {
  if (!key) return "设备未知";
  return key.split("|").filter(Boolean).join(" · ");
}

function zoneLabel(offset) {
  return offset ? `时区 ${offset}` : "时区未知";
}

// ------------------------------------------------------------------ 事件

document.addEventListener("keydown", async (event) => {
  if (state.listeningShortcut) {
    event.preventDefault();
    const target = state.listeningShortcut;
    if (event.key === "Escape") {
      state.listeningShortcut = null;
      syncShortcutUI();
      return;
    }
    if (["Shift", "Control", "Alt", "Meta"].includes(event.key)) return;
    const key = event.key.toLowerCase();
    const note = el("shortcut-note");
    if (event.ctrlKey || event.metaKey || event.altKey || key.length !== 1 || RESERVED_SHORTCUT_KEYS.has(key)) {
      note.hidden = false;
      note.textContent = "请按单个普通字母或数字键（方向键、回车、Delete 与组合键不可覆盖）";
      return;
    }
    const previous = state.shortcuts[target];
    for (const [kind, bound] of Object.entries(state.shortcuts)) {
      if (kind !== target && bound === key) state.shortcuts[kind] = previous;
    }
    state.shortcuts[target] = key;
    saveShortcuts(state.shortcuts);
    state.listeningShortcut = null;
    syncShortcutUI();
    note.hidden = false;
    note.textContent = `已更新快捷键为 ${key.toUpperCase()}`;
    return;
  }

  if (event.altKey || event.ctrlKey || event.metaKey) return;
  const shortcutModal = el("shortcut-modal");
  if (shortcutModal && !shortcutModal.hidden) {
    if (event.key === "Escape" || event.key === "?") {
      event.preventDefault();
      toggleShortcutModal(false);
    }
    return;
  }
  if (state.activeView === "launch") {
    if (event.key === "Escape" && state.workspaceLoaded && !state.launchBusy) {
      setActiveView("review");
    }
    return;
  }
  if (state.activeView === "overview" || state.activeView === "trash" || state.activeView === "library") {
    if (event.key === "Escape") {
      if (state.activeView === "trash" && !el("purge-modal").hidden) {
        el("purge-modal").hidden = true;
      } else {
        setActiveView("review");
      }
    }
    return;
  }
  const tag = event.target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (event.key === "?") {
    event.preventDefault();
    if (state.activeView === "review") recordInteraction("shortcut", { key: "?", action: "help" });
    toggleShortcutModal(true);
    return;
  }
  if (state.activeView === "review" && !event.shiftKey) {
    if (event.key === "ArrowRight") {
      event.preventDefault();
      if (document.activeElement && document.activeElement.tagName === "VIDEO") document.activeElement.blur();
      recordInteraction("shortcut", { key: "ArrowRight", action: "nav_photo" });
      moveFocus(1);
      return;
    }
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      if (document.activeElement && document.activeElement.tagName === "VIDEO") document.activeElement.blur();
      recordInteraction("shortcut", { key: "ArrowLeft", action: "nav_photo" });
      moveFocus(-1);
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (document.activeElement && document.activeElement.tagName === "VIDEO") document.activeElement.blur();
      recordInteraction("shortcut", { key: "ArrowDown", action: "nav_group" });
      navigateCompareVertical(1);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      if (document.activeElement && document.activeElement.tagName === "VIDEO") document.activeElement.blur();
      recordInteraction("shortcut", { key: "ArrowUp", action: "nav_group" });
      navigateCompareVertical(-1);
      return;
    }
  }
  if (event.key === "Escape") {
    if (state.zoom) {
      recordInteraction("shortcut", { key: "Escape", action: "zoom_esc" });
      setZoom(false);
      return;
    }
    if (state.activeView === "review") closeWorkbench();
    return;
  }
  if (event.key === "Enter") {
    if (tag === "BUTTON") return;
    event.preventDefault();
    if (state.activeView === "review") {
      if (isCompareActive()) {
        const grp = focusedGroup();
        const hasPhotoSlot = grp && state.compareSlots.some((id) => {
          const p = findPhoto(grp, id);
          return p && !isVideoPhoto(p);
        });
        if (hasPhotoSlot) {
          recordInteraction("shortcut", { key: "Enter", action: "zoom_enter" });
          setZoom(!state.zoom);
        }
      } else if (!isVideoPhoto(focusedPhoto())) {
        recordInteraction("shortcut", { key: "Enter", action: "zoom_enter" });
        setZoom(!state.zoom);
      }
    } else {
      const group = focusedGroup();
      if (group) openWorkbench(group, state.focus.index);
    }
    return;
  }
  if (state.activeView !== "review") return;
  if (event.key === " ") {
    if (isCompareActive()) {
      event.preventDefault();
      recordInteraction("shortcut", { key: "Space", action: "pick_rest" });
      await pickAndDropRest();
    } else if (isVideoPhoto(focusedPhoto())) {
      event.preventDefault();
      recordInteraction("shortcut", { key: "Space", action: "video_play" });
      toggleDarkroomVideoPlay();
    }
    return;
  }
  if (event.key === "Backspace" || event.key === "Delete") {
    event.preventDefault();
    recordInteraction("shortcut", { key: event.key, action: "drop" });
    await toggleFocused();
    return;
  }
  const key = event.key.toLowerCase();
  if (event.shiftKey && key === state.shortcuts.drop && isCompareActive()) {
    event.preventDefault();
    recordInteraction("shortcut", { key: `Shift+${key.toUpperCase()}`, action: "drop_screen" });
    await dropScreenInCompare();
    return;
  }
  if (key === state.shortcuts.drop) {
    recordInteraction("shortcut", { key: key.toUpperCase(), action: "drop" });
    await toggleFocused();
  } else if (key === state.shortcuts.lock) {
    recordInteraction("shortcut", { key: key.toUpperCase(), action: "lock" });
    await toggleFocusedMark("lock");
  } else if (key === state.shortcuts.star) {
    recordInteraction("shortcut", { key: key.toUpperCase(), action: "star" });
    await toggleFocusedMark("star");
  } else if (key === "q") {
    recordInteraction("shortcut", { key: "Q", action: "queue" });
    state.queueOpen = !state.queueOpen;
    renderWorkbench();
  } else if (key === "i" && !isCompareActive() && isVideoPhoto(focusedPhoto())) {
    event.preventDefault();
    recordInteraction("shortcut", { key: "I", action: "trim_in" });
    await applyVideoTrimPoint("in");
  } else if (key === "o" && !isCompareActive() && isVideoPhoto(focusedPhoto())) {
    event.preventDefault();
    recordInteraction("shortcut", { key: "O", action: "trim_out" });
    await applyVideoTrimPoint("out");
  } else if (key === "i") {
    recordInteraction("shortcut", { key: "I", action: "info" });
    state.info = !state.info;
    renderWorkbench();
  } else if (key === "d") {
    event.preventDefault();
    recordInteraction("shortcut", { key: "D", action: "layout" });
    cycleCompareLayout();
  } else if ((key === "k" || (key === "e" && isCompareActive())) && !event.shiftKey) {
    event.preventDefault();
    recordInteraction("shortcut", { key: key.toUpperCase(), action: "pick_rest" });
    await pickAndDropRest();
  } else if (key === "z" && state.pickUndo) {
    event.preventDefault();
    recordInteraction("shortcut", { key: "Z", action: "undo_pick" });
    await undoPickAndDropRest();
  } else if (["1", "2", "3", "4"].includes(key) && isCompareActive()) {
    const slotIdx = Number(key) - 1;
    if (slotIdx < state.compareSlots.length && state.compareSlots[slotIdx] != null) {
      event.preventDefault();
      recordInteraction("shortcut", { key, action: "slot_focus" });
      focusCompareSlot(slotIdx);
    }
  } else if (key === "v") {
    recordInteraction("shortcut", { key: "V", action: "live_replay" });
    if (isCompareActive()) replayCompareFocusedLive();
    else replayLivePhoto();
  } else if (key === "m") {
    const current = focusedPhoto();
    if (isVideoPhoto(current) || current?.has_live) {
      event.preventDefault();
      recordInteraction("shortcut", { key: "M", action: "mute" });
      toggleMediaMute();
    }
  }
});

function setZoom(zoom, scale = ZOOM_DEFAULT_ENTER) {
  const changed = state.zoom !== zoom;
  if (zoom) {
    state.zoomScale = clampNum(scale, 1.1, ZOOM_MAX);
  } else {
    state.zoomScale = ZOOM_MIN;
    state.zoomPan = { x: 0, y: 0 };
    state.compareSlotOffsets.clear();
  }
  applyZoomTransforms();
  if (changed && state.activeView === "review") {
    showHud(zoom ? `${state.zoomScale.toFixed(1)}× 放大` : "适屏显示", zoom ? "lock" : "muted");
  }
}

el("wb-fit").addEventListener("click", (event) => {
  event.currentTarget.blur();
  recordInteraction("ui_click", { action: "zoom_fit" });
  setZoom(false);
});
el("wb-100").addEventListener("click", (event) => {
  event.currentTarget.blur();
  recordInteraction("ui_click", { action: "zoom_enter" });
  setZoom(true);
});
el("wb-info-toggle").addEventListener("click", () => {
  recordInteraction("ui_click", { action: "info" });
  state.info = !state.info;
  renderWorkbench();
});
el("wb-queue-toggle").addEventListener("click", () => {
  recordInteraction("ui_click", { action: "queue" });
  state.queueOpen = !state.queueOpen;
  renderWorkbench();
});
el("wb-img-b").addEventListener("load", recordDisplayedPhoto);
el("wb-live-badge")?.addEventListener("click", (event) => {
  event.stopPropagation();
  replayLivePhoto();
});
el("wb-live-mute")?.addEventListener("click", (event) => {
  event.stopPropagation();
  toggleMediaMute();
});
el("wb-video-mute")?.addEventListener("click", (event) => {
  event.stopPropagation();
  toggleMediaMute();
});
el("wb-scrubber-play")?.addEventListener("click", (event) => {
  event.stopPropagation();
  recordInteraction("ui_click", { action: "video_play" });
  toggleDarkroomVideoPlay();
});
el("wb-video-fallback-setup")?.addEventListener("click", () => {
  setActiveView("library");
});
el("wb-video")?.addEventListener("click", (event) => {
  if (!isVideoPhoto(focusedPhoto())) return;
  event.stopPropagation();
  toggleDarkroomVideoPlay();
});
el("wb-video")?.addEventListener("play", () => {
  syncDarkroomVideoPlayUI();
  syncVideoTrimLoop(el("wb-video"));
});
el("wb-video")?.addEventListener("pause", syncDarkroomVideoPlayUI);
el("wb-video")?.addEventListener("volumechange", () => {
  const video = el("wb-video");
  if (!video || video.hidden) return;
  if (video.muted !== state.mediaMuted) {
    state.mediaMuted = video.muted;
    saveMediaMuted(state.mediaMuted);
    syncMediaMuteUI();
  }
});
el("wb-video")?.addEventListener("error", () => {
  triggerDarkroomVideoCompat();
});
el("wb-video")?.addEventListener("timeupdate", () => {
  const video = el("wb-video");
  if (!video) return;
  if (state.scrubberDragging || state.trimHandleDragging) return;
  syncVideoTrimLoop(video);
  syncScrubberPlayhead(video);
});
el("wb-video")?.addEventListener("ended", () => {
  const video = el("wb-video");
  if (!video || state.scrubberDragging || state.trimHandleDragging) return;
  const photo = focusedPhoto();
  if (!photo || !isVideoPhoto(photo) || !photo.trim) return;
  const start = Number(photo.trim.start_ms);
  if (!Number.isFinite(start) || start < 0) return;
  try {
    video.currentTime = start / 1000;
  } catch {
    // 未就绪媒体不支持 seek 时静默忽略
  }
  syncScrubberPlayhead(video, start);
  video.play().catch(() => {});
});
el("wb-video")?.addEventListener("loadedmetadata", () => {
  const video = el("wb-video");
  applyPendingVideoSeek(video);
  syncVideoTrimLoop(video);
  syncScrubberPlayhead(video);
});
el("wb-video")?.addEventListener("loadeddata", () => {
  const video = el("wb-video");
  if (video && video.dataset.photo && video.videoWidth === 0) {
    triggerDarkroomVideoCompat();
  }
});
{
  const track = el("wb-filmstrip-track");
  if (track) {
    track.addEventListener("pointerdown", startScrubberDrag);
    track.addEventListener("pointermove", moveScrubberDrag);
    track.addEventListener("pointerup", endScrubberDrag);
    track.addEventListener("pointercancel", endScrubberDrag);
    track.addEventListener("lostpointercapture", () => {
      if (state.scrubberDragging) state.scrubberDragging = false;
    });
  }
  for (const kind of ["start", "end"]) {
    const handle = el(kind === "start" ? "wb-trim-handle-start" : "wb-trim-handle-end");
    if (!handle) continue;
    handle.addEventListener("pointerdown", (event) => beginTrimHandleDrag(kind, event));
    handle.addEventListener("pointermove", (event) => moveTrimHandleDrag(kind, event));
    handle.addEventListener("pointerup", (event) => endTrimHandleDrag(kind, event, false));
    handle.addEventListener("pointercancel", (event) => endTrimHandleDrag(kind, event, true));
    handle.addEventListener("lostpointercapture", () => {
      if (state.trimHandleDragging && state.trimHandleKind === kind) {
        state.trimHandleDragging = false;
        state.trimHandleKind = null;
      }
    });
    handle.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
    });
  }
}
el("wb-trim-clear")?.addEventListener("click", (event) => {
  event.stopPropagation();
  recordInteraction("ui_click", { action: "trim_clear" });
  clearFocusedVideoTrim();
});
el("wb-live-video")?.addEventListener("error", () => {
  triggerLiveVideoCompat();
});
el("wb-live-video")?.addEventListener("loadeddata", () => {
  const video = el("wb-live-video");
  if (video && video.dataset.photo && video.videoWidth === 0) {
    triggerLiveVideoCompat();
  }
});
el("wb-live-video")?.addEventListener("ended", () => {
  if (!state.liveHovering && !state.liveHolding) {
    stopLiveMotionToStill();
  }
});

// Live Photo 桌面悬停（250ms 防抖）与按住播放手势
{
  const frame = el("wb-frame");
  if (frame) {
    frame.addEventListener("pointerenter", (event) => {
      if (event.pointerType !== "mouse" || state.zoom || state.activeView !== "review") return;
      const photo = focusedPhoto();
      if (!photo || !photo.has_live) return;
      clearLiveHoverTimer();
      state.liveHoverTimer = window.setTimeout(() => {
        state.liveHoverTimer = null;
        if (state.zoom || state.activeView !== "review") return;
        const current = focusedPhoto();
        if (!current || !current.has_live) return;
        state.liveHovering = true;
        playLiveMotion();
      }, 250);
    });
    frame.addEventListener("pointerleave", () => {
      clearLiveHoverTimer();
      if (state.liveHovering || state.liveHolding) {
        state.liveHovering = false;
        state.liveHolding = false;
        stopLiveMotionToStill();
      }
    });
    frame.addEventListener("pointerdown", (event) => {
      if (state.zoom || state.activeView !== "review" || event.button !== 0) return;
      if (event.target && event.target.closest(".wb-media-controls, .wb-video-fallback, .wb-trim-bar")) return;
      const photo = focusedPhoto();
      if (!photo || !photo.has_live) return;
      clearLiveHoverTimer();
      state.liveHolding = true;
      playLiveMotion();
    });
    const endHold = () => {
      if (!state.liveHolding) return;
      state.liveHolding = false;
      stopLiveMotionToStill();
    };
    frame.addEventListener("pointerup", endHold);
    frame.addEventListener("pointercancel", endHold);
  }
}
document.addEventListener("visibilitychange", recordDisplayedPhoto);

el("wb-continue").addEventListener("click", () => continueFromNextUnreviewed());
el("wrapup-continue").addEventListener("click", () => continueFromNextUnreviewed());
el("wrapup-resume").addEventListener("click", () => {
  if (goToResume()) {
    openWorkbench(focusedGroup(), state.focus.index);
  }
});
el("wrapup-copy").addEventListener("click", () => copyDroppedList());
el("wrapup-purge").addEventListener("click", () => openPurgeModal());
el("purge-modal-cancel").addEventListener("click", () => {
  el("purge-modal").hidden = true;
});
el("purge-modal-confirm").addEventListener("click", () => confirmPurge());

// 单图暗房：滚轮/双指无模式缩放 + 放大时直接拖拽平移
{
  const image = el("wb-img-b");
  const frame = image.parentElement;
  frame.addEventListener("wheel", (event) => {
    const photo = focusedPhoto();
    if (!photo || isVideoPhoto(photo) || isCompareActive()) return;
    handleZoomWheel(event, frame, image);
  }, { passive: false });

  let dragging = false;
  let originX = 0;
  let originY = 0;
  let startTx = 0;
  let startTy = 0;
  frame.addEventListener("pointerdown", (event) => {
    if (!state.zoom || event.button !== 0 || isCompareActive()) return;
    dragging = true;
    originX = event.clientX;
    originY = event.clientY;
    const { maxTx, maxTy } = zoomMaxTranslate(frame, image, state.zoomScale);
    startTx = state.zoomPan.x * maxTx;
    startTy = state.zoomPan.y * maxTy;
    frame.setPointerCapture(event.pointerId);
    frame.classList.add("is-panning");
  });
  frame.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const { maxTx, maxTy } = zoomMaxTranslate(frame, image, state.zoomScale);
    state.zoomPan = {
      x: maxTx > 0 ? clampNum((startTx + (event.clientX - originX)) / maxTx, -1, 1) : 0,
      y: maxTy > 0 ? clampNum((startTy + (event.clientY - originY)) / maxTy, -1, 1) : 0,
    };
    applyZoomTransforms();
  });
  const endPan = (event) => {
    if (!dragging) return;
    dragging = false;
    try { frame.releasePointerCapture(event.pointerId); } catch { /* ignore */ }
    frame.classList.remove("is-panning");
  };
  frame.addEventListener("pointerup", endPan);
  frame.addEventListener("pointercancel", endPan);
}

function applyGridFilterChange() {
  const visible = visibleGroups();
  if (!state.focus || !visible.some((g) => g.id === state.focus.groupId)) {
    state.focus = visible[0] ? { groupId: visible[0].id, index: 0 } : null;
  }
  renderTimeline();
  renderSidebar();
  updateFocusRing();
  updateActiveDay();
}

el("only-unviewed").addEventListener("change", (event) => {
  state.onlyUnviewed = event.target.checked;
  record("filter", { payload: { name: "only-unviewed", on: event.target.checked } });
  syncHashForView("grid", true);
  applyGridFilterChange();
});

el("only-undone").addEventListener("change", (event) => {
  state.onlyUndone = event.target.checked;
  record("filter", { payload: { name: "only-undone", on: event.target.checked } });
  syncHashForView("grid", true);
  applyGridFilterChange();
});

el("only-starred").addEventListener("change", async (event) => {
  state.onlyStarred = event.target.checked;
  record("filter", { payload: { name: "only-starred", on: event.target.checked } });
  syncHashForView("grid", true);
  await refresh();
});

el("only-flagged").addEventListener("change", async (event) => {
  state.onlyFlagged = event.target.checked;
  record("filter", { payload: { name: "only-flagged", on: event.target.checked } });
  await refresh();
});

el("diagnostic").addEventListener("change", (event) => {
  state.diagnostic = event.target.checked;
  record("diagnostic", { payload: { on: state.diagnostic } });
  renderAgreement();
  renderWorkbench();
});

el("done-review").addEventListener("click", () => setActiveView("trash"));
el("done-dismiss").addEventListener("click", () => {
  state.doneDismissed = true;
  renderProgress();
});

el("batch-undo").addEventListener("click", () => undoSingleBatch());
el("batch-dismiss").addEventListener("click", () => {
  state.batch = null;
  showBatchBar();
});

el("view-overview").addEventListener("click", () => setActiveView("overview"));
el("view-review").addEventListener("click", () => setActiveView("review"));
el("view-grid").addEventListener("click", () => setActiveView("grid"));
el("nav-trash").addEventListener("click", () => setActiveView("trash"));
el("nav-library").addEventListener("click", () => setActiveView("library"));

el("ov-go-review").addEventListener("click", () => setActiveView("review"));
el("ov-go-album").addEventListener("click", () => openAlbumWithFilter({}));
el("ov-go-trash").addEventListener("click", () => setActiveView("trash"));
el("ov-open-trash").addEventListener("click", () => setActiveView("trash"));
el("ov-empty-switch").addEventListener("click", () => openLaunchView());
el("ov-pick-star").addEventListener("click", () => openAlbumWithFilter({ mark: "star" }));

window.addEventListener("hashchange", () => {
  if (!state.workspaceLoaded) return;
  const { view, params } = readHashRoute();
  if (!view) return;
  if (view === "grid") {
    applyAlbumParamsFromHash(params);
    if (state.activeView === "grid") {
      applyGridFilterChange();
      return;
    }
  }
  if (view !== state.activeView) {
    setActiveView(view, { skipHash: true });
  }
});
el("rail-brand-btn").addEventListener("click", () => openLaunchView());
el("library-switch-folder").addEventListener("click", () => openLaunchView());
el("launch-back").addEventListener("click", () => {
  if (state.workspaceLoaded) setActiveView("review");
});
el("launch-pick-btn").addEventListener("click", () => pickFolder());
el("launch-form").addEventListener("submit", (event) => {
  event.preventDefault();
  openWorkspace(el("launch-folder-input").value);
});
el("launch-folder-input").addEventListener("input", () => setLaunchError(""));
el("shortcut-modal-close").addEventListener("click", () => toggleShortcutModal(false));
el("shortcut-modal").addEventListener("click", (event) => {
  if (event.target === el("shortcut-modal")) toggleShortcutModal(false);
});
const toggleTheme = () => {
  const current = document.documentElement.dataset.theme === "light" ? "light" : "dark";
  applyTheme(current === "light" ? "dark" : "light", true);
};
el("theme-toggle").addEventListener("click", toggleTheme);
el("launch-theme-toggle").addEventListener("click", toggleTheme);
applyTheme(loadTheme(), false);

el("wb-filter-unreviewed").addEventListener("click", () => setWorkbenchFilter("unreviewed"));
el("wb-filter-all").addEventListener("click", () => setWorkbenchFilter("all"));
el("wb-show-all").addEventListener("click", () => setWorkbenchFilter("all"));
el("wb-empty-grid").addEventListener("click", () => setActiveView("grid"));

el("wb-prev-photo").addEventListener("click", () => moveFocus(-1));
el("wb-next-photo").addEventListener("click", () => moveFocus(1));
el("wb-drop").addEventListener("click", toggleFocused);
el("wb-pick-rest")?.addEventListener("click", (event) => {
  event.currentTarget.blur();
  recordInteraction("ui_click", { action: "pick_rest" });
  pickAndDropRest();
});
el("wb-compare-layout")?.addEventListener("click", (event) => {
  event.currentTarget.blur();
  recordInteraction("ui_click", { action: "layout" });
  cycleCompareLayout();
});
el("wb-compare-sort")?.addEventListener("click", (event) => {
  event.currentTarget.blur();
  recordInteraction("ui_click", { action: "sort" });
  toggleCompareSort();
});
el("album-search-form")?.addEventListener("submit", (event) => {
  event.preventDefault();
  const input = el("album-search-input");
  runAlbumSearch(input ? input.value : "");
});
el("album-search-input")?.addEventListener("input", () => {
  const input = el("album-search-input");
  const clearBtn = el("album-search-clear");
  if (clearBtn) clearBtn.hidden = !(input && input.value.trim());
  if (input && !input.value.trim() && state.searchResult) {
    clearAlbumSearch();
  }
});
el("album-search-input")?.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    clearAlbumSearch();
    event.currentTarget.blur();
  }
});
el("album-search-clear")?.addEventListener("click", () => {
  clearAlbumSearch();
  el("album-search-input")?.focus();
});
el("search-index-toggle")?.addEventListener("click", async () => {
  const toggle = el("search-index-toggle");
  if (toggle && toggle.dataset.action === "pause") await pauseSearchIndex();
  else await startSearchIndex();
});
el("search-profile-select")?.addEventListener("change", async (event) => {
  const select = event.currentTarget;
  if (!select) return;
  await updateSearchProfile(String(select.value || "auto"));
});
el("pick-undo-btn")?.addEventListener("click", () => {
  recordInteraction("ui_click", { action: "undo_pick" });
  undoPickAndDropRest();
});
el("pick-undo-dismiss")?.addEventListener("click", () => hidePickUndoBar());
el("wb-star").addEventListener("click", () => toggleFocusedMark("star"));
el("wb-lock").addEventListener("click", () => toggleFocusedMark("lock"));
el("wb-skip").addEventListener("click", () => moveCluster(1));

for (const button of document.querySelectorAll("#shortcut-list .shortcut-key")) {
  button.addEventListener("click", () => {
    const kind = button.dataset.shortcut;
    state.listeningShortcut = state.listeningShortcut === kind ? null : kind;
    el("shortcut-note").hidden = true;
    syncShortcutUI();
  });
}
el("shortcut-reset").addEventListener("click", () => {
  state.shortcuts = { ...DEFAULT_SHORTCUTS };
  saveShortcuts(state.shortcuts);
  state.listeningShortcut = null;
  syncShortcutUI();
  el("shortcut-note").hidden = false;
  el("shortcut-note").textContent = "已恢复默认快捷键（不要 X · 保护 A · 星标 S）";
});

el("btn-rebuild-group").addEventListener("click", applyGroupSettings);
el("btn-save-default-config").addEventListener("click", saveDefaultConfig);
el("btn-run-embed").addEventListener("click", triggerEmbed);
el("btn-setup-model").addEventListener("click", setupVisionModel);
el("btn-setup-video")?.addEventListener("click", setupVideoSupport);
el("btn-reveal-cache")?.addEventListener("click", revealCacheDir);
el("btn-copy-cache-dir")?.addEventListener("click", async () => {
  const path = el("cache-dir-path")?.textContent?.trim() || "";
  const btn = el("btn-copy-cache-dir");
  if (!path || !btn) return;
  try {
    await navigator.clipboard.writeText(path);
    btn.textContent = "已复制路径";
  } catch {
    btn.textContent = "请手动复制";
  }
  window.setTimeout(() => {
    btn.textContent = "复制路径";
  }, 1800);
});
el("btn-copy-video-cmd")?.addEventListener("click", async () => {
  const cmd = el("video-setup-cmd")?.textContent?.trim() || "uv sync --extra video";
  const btn = el("btn-copy-video-cmd");
  try {
    await navigator.clipboard.writeText(cmd);
    btn.textContent = "已复制";
  } catch {
    btn.textContent = "请手动复制";
  }
  window.setTimeout(() => {
    btn.textContent = "复制命令";
  }, 1800);
});
el("grid-video-preview-mode")?.addEventListener("change", (event) => {
  setGridVideoPreviewMode(event.target.value);
});
el("cfg-grid-video-preview")?.addEventListener("change", (event) => {
  setGridVideoPreviewMode(event.target.value);
});
el("cfg-visual-model").addEventListener("change", renderClusteringSettings);
el("btn-copy-setup-cmd").addEventListener("click", async () => {
  const cmd = el("model-setup-cmd")?.textContent?.trim() || "uv run cull config";
  const btn = el("btn-copy-setup-cmd");
  try {
    await navigator.clipboard.writeText(cmd);
    btn.textContent = "已复制";
  } catch {
    btn.textContent = "请手动复制";
  }
  window.setTimeout(() => {
    btn.textContent = "复制命令";
  }, 1800);
});

async function bootstrap() {
  syncShortcutUI();
  syncMediaMuteUI();
  syncGridVideoPreviewUI();
  if (state.workspaceLoaded) {
    const fromHash = readHashView();
    if (fromHash) {
      state.activeView = fromHash;
      syncViewMode();
    }
    record("session_start");
    await refresh();
    await initSearchIndexStatus();
    return;
  }
  syncViewMode();
  await fetchWorkspace();
}

bootstrap();
