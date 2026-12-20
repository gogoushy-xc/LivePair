// Livepair v4 Eagle Craft 前端模块：core.js
'use strict';

// ==================== 全局状态与鉴权 ====================
const LP_TOKEN = (() => {
  const qs = new URLSearchParams(window.location.search);
  const t = qs.get('token') || '';
  if (t && window.history && window.history.replaceState) {
    window.history.replaceState({}, '', window.location.pathname);
  }
  return t;
})();

const DEFAULT_PHOTO_CATS_LIST = [
  { key: 'selfshot',   name: '拍摄文件', color: '#3B82F6', structure: 'year', builtin: true, enabled: true, prompt: '真实相机或手机拍摄的日常照片' },
  { key: 'screenshot', name: '截图',     color: '#10B981', structure: 'flat', builtin: true, enabled: true, prompt: '手机或电脑直接截屏、聊天记录' },
  { key: 'meme',       name: '表情包',   color: '#F59E0B', structure: 'flat', builtin: true, enabled: true, prompt: '带配字的表情包、梗图、贴纸' },
  { key: 'web',        name: '网图',     color: '#8B5CF6', structure: 'flat', builtin: true, enabled: true, prompt: '网页保存的海报、壁纸、商品图' },
];

const PHOTO_CATS = {
  selfshot:    { name: '拍摄文件', cls: 'c-self', color: '#3B82F6' },
  screenshot:  { name: '截图',     cls: 'c-shot', color: '#10B981' },
  meme:        { name: '表情包',   cls: 'c-meme', color: '#F59E0B' },
  web:         { name: '网图',     cls: 'c-web',  color: '#8B5CF6' },
  unconfirmed: { name: '待确认',   cls: 'c-wait', color: '#666B75' },
};

const VIDEO_CATS = {
  video_shot:   { name: '拍摄视频', cls: 'c-self' },
  video_screen: { name: '录屏',     cls: 'c-shot' },
  video_short:  { name: '短视频',   cls: 'c-meme' },
  video_other:  { name: '其他视频', cls: 'c-web' },
  unlabeled:    { name: '未分析',   cls: 'c-wait' },
};

const PHOTO_COL_DEFS = [
  { key: 'label_name', label: '分类',     sort: 'label' },
  { key: 'conf_text',  label: '置信度',   sort: 'conf' },
  { key: 'evidence',   label: '依据',     sort: '' },
  { key: 'dims',       label: '分辨率',   sort: 'dims' },
  { key: 'size_text',  label: '大小',     sort: 'size' },
  { key: 'device',     label: '拍摄设备', sort: '' },
  { key: 'taken_at',   label: '拍摄时间', sort: 'taken' },
  { key: 'folder',     label: '所在目录', sort: '' },
  { key: 'disk',       label: '盘型',     sort: '' },
  { key: 'modified',   label: '修改时间', sort: '' },
];

const state = {
  view: 'overview',
  overview: null,
  settings: null,
  photoCategories: DEFAULT_PHOTO_CATS_LIST.map(x => ({ ...x })),
  tasks: { main: { running: false, seq: 0, finished_seq: 0 }, ai: { running: false, seq: 0, finished_seq: 0, batch_no: 0 } },
  pollTimer: null,
  pollInFlight: false,
  pollPending: false,
  tasksSynced: false,
  busyAction: false,
  dupReqSeq: 0,
  liveReqSeq: 0,
  photoReqSeq: 0,
  videoReqSeq: 0,
  lastMainRunning: false,
  lastAiRunning: false,
  lastAiBatchNo: 0,
  lastMainFinishedSeq: 0,
  lastAiFinishedSeq: 0,
  lastMainStage: '',
  cacheEpoch: '',
  inspectorUserCollapsed: false,

  // 重复文件
  dupKind: 'all',
  dupPage: 1,
  dupData: { groups: [], all_ids: [], counts: { all: 0, photo: 0, video: 0 }, total: 0, page: 1, page_size: 40, dup_action: 'recycle' },
  dupSelected: new Set(),

  // 动态照片
  liveTier: 'certain',
  liveDarkroom: false,
  liveDarkroomIdx: 0,
  livePage: 1,
  liveData: { items: [], all_ids: [], conflict_groups: [], counts: { certain: 0, strong: 0, possible: 0, conflict: 0 }, total: 0, page: 1, page_size: 50, folded: 0 },
  liveSelected: new Set(),
  liveConflictSel: new Map(),
  liveConflictChecked: new Set(),

  // 照片分类
  photoCat: 'unconfirmed',
  photoYear: '',
  photoDevice: '',
  photoExt: '',
  photoPage: 1,
  photoOrder: 'desc',
  photoMode: 'grid',
  photoClusterMode: false,
  photoBatchOnly: false,
  photoPendingRefresh: false,
  photoData: { items: [], all_ids: [], counts: { unconfirmed: 0, selfshot: 0, screenshot: 0, meme: 0, web: 0, all: 0 }, facets: { years: [], devices: [], exts: [] }, total: 0, page: 1, page_size: 60, stale: 0 },
  photoClusters: [],
  photoSelected: new Set(),
  photoLastClickId: null,
  photoUndoStack: [],
  photoCols: ['label_name', 'conf_text', 'evidence', 'dims', 'size_text', 'device', 'taken_at', 'folder'],
  lightboxPhotoId: null,

  // 视频分类
  videoCat: 'all',
  videoPage: 1,
  videoMode: 'grid',
  videoData: { items: [], all_ids: [], counts: { all: 0, unlabeled: 0, video_shot: 0, video_screen: 0, video_short: 0, video_other: 0 }, total: 0, page: 1, page_size: 60 },
  videoSelected: new Set(),
  videoLastClickId: null,

  // 设置与历史
  settingTab: 'dirs',
  historyData: null,
  historyExpanded: new Set(),
  historyDetails: new Map(),
  historyCacheCandidates: [],

  // 媒体索引
  itemCache: new Map(),
};

const SKETCH_ICONS = {
  unconfirmed: `<svg class="ico" viewBox="0 0 24 24"><path d="M12.1 4.4a7.6 7.6 0 1 0 7.5 7.8 7.6 7.6 0 0 0-7.5-7.8Z"/><path d="M9.8 9.6c.4-1.3 1.4-2 2.5-1.9 1.2.1 2 .9 1.9 2-.1 1-1.2 1.5-2 2.2-.3.3-.3.7-.3 1.1"/><circle cx="12" cy="16.4" r="0.7" fill="currentColor"/></svg>`,
  selfshot:    `<svg class="ico" viewBox="0 0 24 24"><path d="M4.4 8.6c1.5-.2 2.9-.3 4.2-.3l1.1-2.2c.2-.4.6-.6 1-.6h2.7c.4 0 .8.2 1 .6l1.1 2.2c1.4 0 2.8.1 4.1.3.6.1 1 .6 1 1.2v7.6c0 .6-.4 1.1-1 1.2-4.8.4-10.4.4-15.2 0-.6-.1-1-.6-1-1.2V9.8c0-.6.4-1.1 1-1.2Z"/><path d="M12.1 10.6a3.1 3.1 0 1 0 3 3.2 3.1 3.1 0 0 0-3-3.2Z"/></svg>`,
  screenshot:  `<svg class="ico" viewBox="0 0 24 24"><path d="M7.6 4.2c2.9-.3 5.9-.3 8.8 0 .7.1 1.2.6 1.2 1.3v13c0 .7-.5 1.2-1.2 1.3-2.9.3-5.9.3-8.8 0-.7-.1-1.2-.6-1.2-1.3v-13c0-.7.5-1.2 1.2-1.3Z"/><path d="M10.4 17.2h3.2"/></svg>`,
  meme:        `<svg class="ico" viewBox="0 0 24 24"><path d="M12.2 4.3a7.8 7.8 0 1 0 7.5 8 7.8 7.8 0 0 0-7.5-8Z"/><path d="M9.1 10.2v.6M14.9 10.2v.6"/><path d="M8.8 14.1c1 1.5 2.2 2.2 3.3 2.2 1.2 0 2.3-.7 3.2-2.1"/></svg>`,
  web:         `<svg class="ico" viewBox="0 0 24 24"><path d="M12.1 4.4a7.7 7.7 0 1 0 7.6 7.8 7.7 7.7 0 0 0-7.6-7.8Z"/><path d="M4.6 12.1c4.9-.2 9.9-.2 14.8 0"/><path d="M12 4.4c-2.3 2.4-2.4 12.8 0 15.2M12.2 4.4c2.3 2.4 2.4 12.8 0 15.2"/></svg>`,
  all:         `<svg class="ico" viewBox="0 0 24 24"><path d="M4.6 6.4c4.7-.5 10.2-.5 14.8.1.6.1 1 .6 1 1.2v9.6c0 .6-.5 1.1-1.1 1.2-4.8.4-10 .4-14.6-.1-.6-.1-1.1-.6-1.1-1.2V7.6c0-.6.4-1.1 1-1.2Z"/><path d="M7.6 15.1c1.7-1.9 3.2-3.2 4.2-3.2 1.1 0 2.1 1.3 3.2 1.2 1-.1 2.1-1 3.2-2.1"/></svg>`,
  custom:      `<svg class="ico" viewBox="0 0 24 24"><path d="M4.6 7.4c2.1-.2 4.1-.2 5.4 0l1.6 1.8c2.6-.1 5.3-.1 7.8.2.6.1 1 .6 1 1.2v7.2c0 .6-.5 1.1-1.1 1.2-4.8.4-10 .4-14.7-.1-.6-.1-1-.6-1-1.2V8.6c0-.6.4-1.1 1-1.2Z"/></svg>`,
};

function getCatSketchIcon(key) {
  return SKETCH_ICONS[key] || SKETCH_ICONS.custom;
}

function syncSidebarRail() {
  const rail = document.getElementById('navRail');
  if (rail) rail.style.opacity = '0';
}

// ==================== 动态分类辅助 ====================
function syncPhotoCategories(list) {
  if (!Array.isArray(list) || !list.length) return;
  state.photoCategories = list.map(c => ({ ...c }));
  for (const c of list) {
    PHOTO_CATS[c.key] = {
      name: c.name || c.key,
      cls: PHOTO_CATS[c.key]?.cls || 'c-self',
      color: c.color || '#3B82F6',
    };
  }
  if (typeof renderSidebarCategories === 'function') renderSidebarCategories();
}

function getPhotoCat(key) {
  const found = (state.photoCategories || []).find(c => c.key === key);
  if (found) return found;
  if (key === 'unconfirmed') return { key: 'unconfirmed', name: '待确认', color: '#666B75', enabled: true };
  const fb = PHOTO_CATS[key] || PHOTO_CATS.unconfirmed;
  return { key, name: fb.name, color: fb.color || '#666B75', enabled: true };
}

function getEnabledPhotoCats() {
  return (state.photoCategories || []).filter(c => c.enabled !== false);
}

// ==================== 基础工具 ====================
function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString('zh-CN');
}

function fmtEta(sec) {
  if (sec == null || sec <= 0) return '';
  if (sec < 60) return `约剩 ${sec} 秒`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `约剩 ${m} 分 ${s} 秒`;
}

let _toastTimer = null;
function toast(msg, ms = 2800, undoFn = null) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.innerHTML = '';
  const span = document.createElement('span');
  span.textContent = msg;
  el.appendChild(span);
  if (typeof undoFn === 'function') {
    const btn = document.createElement('button');
    btn.className = 'toast-undo';
    btn.textContent = '撤销';
    btn.onclick = () => {
      el.classList.remove('show');
      undoFn();
    };
    el.appendChild(btn);
  }
  el.classList.add('show');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove('show'), ms);
}

let _hudTimer = null;
function showHud(html) {
  const el = document.getElementById('hudFlash');
  if (!el) return;
  el.innerHTML = html;
  el.classList.add('show');
  clearTimeout(_hudTimer);
  _hudTimer = setTimeout(() => el.classList.remove('show'), 950);
}

function debounce(fn, delay = 260) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), delay);
  };
}

async function apiGet(path) {
  const headers = {};
  if (LP_TOKEN) headers['X-LP-Token'] = LP_TOKEN;
  const resp = await fetch(path, { credentials: 'same-origin', cache: 'no-store', headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `请求失败 (${resp.status})`);
  return data;
}

async function apiPost(path, body = {}, silent = false) {
  const headers = { 'Content-Type': 'application/json' };
  if (LP_TOKEN) headers['X-LP-Token'] = LP_TOKEN;
  const resp = await fetch(path, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: JSON.stringify(body || {}),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = data.error || `操作失败 (${resp.status})`;
    if (!silent) toast(err, 3600);
    throw new Error(err);
  }
  return data;
}

function cacheMeta(item) {
  if (!item || !item.id) return;
  const key = Number(item.id);
  if (state.itemCache.has(key)) state.itemCache.delete(key);
  state.itemCache.set(key, item);
  if (state.itemCache.size > 800) {
    const oldest = state.itemCache.keys().next().value;
    if (oldest !== undefined) state.itemCache.delete(oldest);
  }
}

function _mediaVersion(id) {
  const ep = state.cacheEpoch || '0';
  const it = state.itemCache.get(Number(id));
  if (it && (it.size || it.mtime_ts)) {
    return `${ep}_${it.size || 0}_${it.mtime_ts || 0}`;
  }
  return ep;
}

function thumbUrl(id, mode = 'photo') {
  return `/api/thumb?id=${encodeURIComponent(id)}&mode=${encodeURIComponent(mode)}&v=${encodeURIComponent(_mediaVersion(id))}`;
}

function mediaUrl(id) {
  return `/api/media?id=${encodeURIComponent(id)}&v=${encodeURIComponent(_mediaVersion(id))}`;
}

function previewUrl(id) {
  return mediaUrl(id);
}

// ==================== 布局折叠与悬浮菜单 ====================
function toggleLeftSidebar() {
  const sb = document.getElementById('appSidebar');
  if (!sb) return;
  const collapsed = sb.classList.toggle('collapsed');
  try { localStorage.setItem('lp_sidebar_collapsed', collapsed ? '1' : '0'); } catch (_e) {}
}

function toggleInspector() {
  const insp = document.getElementById('photoInspector');
  if (!insp) return;
  const collapsed = insp.classList.toggle('collapsed');
  state.inspectorUserCollapsed = collapsed;
}

function closeAllPopovers() {
  let closed = false;
  document.querySelectorAll('.popover-menu.open').forEach(m => {
    m.classList.remove('open');
    closed = true;
  });
  const col = document.getElementById('photoColPop');
  if (col && col.classList.contains('open')) {
    col.classList.remove('open');
    closed = true;
  }
  const flt = document.getElementById('photoFilterPop');
  if (flt && flt.classList.contains('open')) {
    flt.classList.remove('open');
    closed = true;
  }
  return closed;
}

// ==================== 视图导航 ====================
function goView(v) {
  state.view = v;
  document.querySelectorAll('.nav-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.view === v);
  });
  document.querySelectorAll('.view').forEach(sec => {
    sec.classList.toggle('active', sec.id === 'view-' + v);
  });
  closeAllPopovers();
  if (typeof renderSidebarCategories === 'function') renderSidebarCategories();
  requestAnimationFrame(syncSidebarRail);
  if (v === 'overview') loadOverview();
  else if (v === 'dups') loadDups(state.dupPage);
  else if (v === 'live') loadLive(state.livePage);
  else if (v === 'photos') loadPhotos(state.photoPage);
  else if (v === 'videos') loadVideos(state.videoPage);
}
