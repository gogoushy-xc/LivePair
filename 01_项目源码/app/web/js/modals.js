// Livepair Studio v3 前端模块：modals.js
// ==================== 一键托管可靠项 ====================
async function openOneClickModal() {
  try {
    const p = await apiGet('/api/oneclick/preview');
    const isDel = p.dup_action === 'delete';
    const actText = isDel ? '永久删除' : (p.dup_action === 'stage' ? '移入暂存' : '移入回收站');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">一键整理当前可靠项</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div class="preview-split">
          <div class="check-list">
            <label class="check-row">
              <input type="checkbox" id="ocDup" ${p.dups.groups ? 'checked' : ''}>
              <div>
                <div style="font-weight:600">清理完全重复副本（${fmtNum(p.dups.groups)} 组）</div>
                <div class="set-hint">方式：${actText}，释放 ${esc(p.dups.bytes_text)}</div>
              </div>
            </label>
            <label class="check-row">
              <input type="checkbox" id="ocLive" ${p.live.ready ? 'checked' : ''}>
              <div>
                <div style="font-weight:600">实况确信档 + 已确认项（${fmtNum(p.live.ready)} 组）</div>
                <div class="set-hint">不碰「证据充分/可能/冲突」档</div>
              </div>
            </label>
            <label class="check-row">
              <input type="checkbox" id="ocPhoto" ${p.photo_count ? 'checked' : ''}>
              <div>
                <div style="font-weight:600">已明确分类的照片（${fmtNum(p.photo_count)} 张）</div>
                <div class="set-hint">「待确认」全部留在原地</div>
              </div>
            </label>
            <label class="check-row">
              <input type="checkbox" id="ocVideo" ${p.video_count ? 'checked' : ''}>
              <div>
                <div style="font-weight:600">已分类的普通视频（${fmtNum(p.video_count)} 个）</div>
                <div class="set-hint">「未分析」全部留在原地</div>
              </div>
            </label>
          </div>
          <div>
            <div class="set-label" style="margin-bottom:6px">目标目录预览 ${p.target_free_text ? `(剩余 ${esc(p.target_free_text)})` : ''}</div>
            <div class="tree-box">${esc(p.tree)}</div>
          </div>
        </div>
        ${isDel ? `<div class="err-note">当前重复清理方式设为「永久删除」，若勾选清理重复需输入「删除」：</div>
                   <input class="set-input" id="ocConfirmWord" placeholder="请输入：删除">` : ''}
        <div class="safe-note">仅执行你勾选的可靠项，其余模糊项完全不动；搬动批次支持随时撤回。</div>
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">目标：${esc(p.target || '尚未设置')}</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" onclick="execOneClick()">开始执行勾选项目</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

async function execOneClick() {
  const payload = {
    do_dup: Boolean(document.getElementById('ocDup')?.checked),
    do_live: Boolean(document.getElementById('ocLive')?.checked),
    do_photo: Boolean(document.getElementById('ocPhoto')?.checked),
    do_video: Boolean(document.getElementById('ocVideo')?.checked),
    confirm_word: (document.getElementById('ocConfirmWord')?.value || '').trim(),
  };
  try {
    await apiPost('/api/oneclick/exec', payload);
    closeModal();
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

// ==================== 分页组件 ====================
function renderPager(elId, page, pageSize, total, onGo) {
  const el = document.getElementById(elId);
  if (!el) return;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  if (pages <= 1) {
    el.innerHTML = total ? `<span>共 ${fmtNum(total)} 项</span>` : '';
    return;
  }
  el.innerHTML = `
    <button class="btn btn-sm" ${page <= 1 ? 'disabled' : ''} id="${elId}_prev">上一页</button>
    <span>第 ${page} / ${pages} 页（共 ${fmtNum(total)} 项）</span>
    <input class="pager-jump" id="${elId}_jump" type="number" min="1" max="${pages}" value="${page}" title="输入页码回车跳转">
    <button class="btn btn-sm" ${page >= pages ? 'disabled' : ''} id="${elId}_next">下一页</button>
  `;
  const prevBtn = document.getElementById(`${elId}_prev`);
  const nextBtn = document.getElementById(`${elId}_next`);
  const jumpInp = document.getElementById(`${elId}_jump`);
  if (prevBtn) prevBtn.onclick = () => onGo(page - 1);
  if (nextBtn) nextBtn.onclick = () => onGo(page + 1);
  if (jumpInp) {
    jumpInp.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') {
        const target = Math.max(1, Math.min(pages, Number(jumpInp.value) || 1));
        if (target !== page) onGo(target);
      }
    });
  }
}

// ==================== 媒体灯箱（缩放 / 平移 / 旋转 / 预加载 / 胶片条） ====================
const _lbView = { scale: 1, rotate: 0, tx: 0, ty: 0 };

function _applyLbTransform() {
  const img = document.getElementById('lbMainImg');
  if (!img) return;
  img.style.transform = `translate(${_lbView.tx}px, ${_lbView.ty}px) scale(${_lbView.scale}) rotate(${_lbView.rotate}deg)`;
  img.style.cursor = _lbView.scale > 1.01 ? 'grab' : 'zoom-in';
  const badge = document.getElementById('lbZoomBadge');
  if (badge) badge.textContent = `${Math.round(_lbView.scale * 100)}%`;
}

function lbZoom(delta) {
  _lbView.scale = Math.max(0.5, Math.min(4, Number((_lbView.scale + delta).toFixed(2))));
  if (_lbView.scale <= 1.01) { _lbView.tx = 0; _lbView.ty = 0; }
  _applyLbTransform();
}

function lbRotate(deg = 90) {
  _lbView.rotate = (_lbView.rotate + deg) % 360;
  _applyLbTransform();
}

function lbResetView() {
  _lbView.scale = 1;
  _lbView.rotate = 0;
  _lbView.tx = 0;
  _lbView.ty = 0;
  _applyLbTransform();
}

function _preloadAdjacentPhotos(fileId) {
  const items = (state.photoData && state.photoData.items) || [];
  if (!items.length) return;
  const idx = items.findIndex(x => Number(x.id) === Number(fileId));
  if (idx < 0) return;
  for (const offset of [1, -1, 2, -2]) {
    const nb = items[idx + offset];
    if (nb && nb.kind !== 'video') {
      const pre = new Image();
      pre.src = mediaUrl(nb.id);
    }
  }
}

function _bindLbMediaEvents() {
  const stage = document.getElementById('lbMediaStage');
  const img = document.getElementById('lbMainImg');
  if (!stage || !img) return;

  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    const step = e.deltaY < 0 ? 0.25 : -0.25;
    lbZoom(step);
  }, { passive: false });

  img.addEventListener('dblclick', (e) => {
    e.preventDefault();
    if (_lbView.scale > 1.05 || _lbView.rotate !== 0) lbResetView();
    else { _lbView.scale = 2; _applyLbTransform(); }
  });

  let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;
  img.addEventListener('mousedown', (e) => {
    if (e.button !== 0 || _lbView.scale <= 1.01) return;
    e.preventDefault();
    dragging = true;
    sx = e.clientX; sy = e.clientY;
    ox = _lbView.tx; oy = _lbView.ty;
    img.style.cursor = 'grabbing';
  });
  const onMove = (e) => {
    if (!dragging) return;
    _lbView.tx = ox + (e.clientX - sx);
    _lbView.ty = oy + (e.clientY - sy);
    _applyLbTransform();
  };
  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    _applyLbTransform();
  };
  window.addEventListener('mousemove', onMove);
  window.addEventListener('mouseup', onUp);
  stage._lbCleanup = () => {
    window.removeEventListener('mousemove', onMove);
    window.removeEventListener('mouseup', onUp);
  };
}

function openLightbox(fileId) {
  const prevStage = document.getElementById('lbMediaStage');
  if (prevStage && typeof prevStage._lbCleanup === 'function') prevStage._lbCleanup();

  const it = state.itemCache.get(Number(fileId));
  if (!it) {
    toast('未找到该文件信息');
    return;
  }
  _lbView.scale = 1;
  _lbView.rotate = 0;
  _lbView.tx = 0;
  _lbView.ty = 0;

  const isPhoto = it.kind !== 'video' && state.view === 'photos';
  state.lightboxPhotoId = isPhoto ? Number(it.id) : null;
  const mediaHtml = it.kind === 'video'
    ? `<video src="${mediaUrl(it.id)}" controls autoplay preload="metadata"></video>`
    : `<img id="lbMainImg" src="${mediaUrl(it.id)}" alt="${esc(it.name)}" draggable="false">`;
  const cats = isPhoto ? getEnabledPhotoCats() : [];
  const catBarHtml = isPhoto ? `
    <div class="lb-cat-bar">
      ${cats.map((c, i) => `
        <button class="cat-pill ${it.label === c.key ? 'active' : ''}" onclick="relabelPhotos('${esc(c.key)}', [${it.id}], true)">
          <span class="cat-dot" style="background:${esc(c.color || '#3B82F6')};width:6px;height:6px"></span>
          <span>${esc(c.name)}</span>
          ${i < 9 ? `<kbd>${i + 1}</kbd>` : ''}
        </button>`).join('')}
    </div>` : '';

  // 胶片缩略图条（当前页窗口）
  let filmstripHtml = '';
  let idxLabel = '';
  if (isPhoto) {
    const items = (state.photoData && state.photoData.items) || [];
    const curIdx = items.findIndex(x => Number(x.id) === Number(it.id));
    if (curIdx >= 0 && items.length > 1) {
      idxLabel = `${curIdx + 1} / ${items.length}`;
      const lo = Math.max(0, curIdx - 5);
      const hi = Math.min(items.length, lo + 11);
      const slice = items.slice(lo, hi);
      filmstripHtml = `
        <div class="lb-filmstrip">
          ${slice.map(x => `
            <button class="lb-film-item ${Number(x.id) === Number(it.id) ? 'active' : ''}" onclick="jumpPhotoLightbox(${x.id})" title="${esc(x.name)}">
              <img src="${thumbUrl(x.id)}" decoding="async" alt="">
            </button>`).join('')}
        </div>`;
    }
  }

  const toolsHtml = it.kind !== 'video' ? `
    <div class="lb-tools">
      <button class="btn btn-ghost btn-sm" onclick="lbZoom(-0.25)" title="缩小 (-)">−</button>
      <span class="lb-zoom-badge" id="lbZoomBadge" onclick="lbResetView()" title="点击复位 100% (0)">100%</span>
      <button class="btn btn-ghost btn-sm" onclick="lbZoom(0.25)" title="放大 (+)">+</button>
      <button class="btn btn-ghost btn-sm" onclick="lbRotate(90)" title="旋转 90° (R)">↻</button>
      ${idxLabel ? `<span class="lb-idx-badge">${idxLabel}</span>` : ''}
    </div>` : '';

  showModal(`
    <div class="modal-head">
      <div class="modal-title" title="${esc(it.path)}">${esc(it.name)}</div>
      <div style="display:flex;align-items:center;gap:6px">
        ${toolsHtml}
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
    </div>
    <div class="modal-body">
      <div class="lb-stage-wrap">
        ${isPhoto ? `<button class="lb-nav-btn prev" onclick="stepPhotoLightbox(-1)" title="上一张 (←)">‹</button>` : ''}
        <div class="lb-media" id="lbMediaStage">${mediaHtml}</div>
        ${isPhoto ? `<button class="lb-nav-btn next" onclick="stepPhotoLightbox(1)" title="下一张 (→)">›</button>` : ''}
      </div>
      ${filmstripHtml}
      ${catBarHtml}
      <div class="lb-kv">
        <div><strong>分辨率</strong><span>${esc(it.dims)}</span></div>
        <div><strong>体积</strong><span>${esc(it.size_text)} · ${esc(it.disk)}盘</span></div>
        <div><strong>拍摄时间</strong><span>${esc(it.taken_at)}（${esc(it.taken_src)}）</span></div>
        <div><strong>设备</strong><span>${esc(it.device)}</span></div>
        <div style="grid-column:1/-1"><strong>原路径</strong><span style="word-break:break-all">${esc(it.path)}</span></div>
      </div>
    </div>
    <div class="modal-foot">
      <span style="font-size:11px;color:var(--dim)">${isPhoto ? '←/→ 切图 · 滚轮/± 缩放 · R 旋转 · 1–9 秒标分类 · F 定位 · Space/Esc 关闭' : '按 Esc 关闭预览'}</span>
      <div style="display:flex;gap:8px">
        <button class="btn btn-sm" onclick="openInSystem(${it.id}, true)">打开所在文件夹</button>
        <button class="btn btn-sm btn-primary" onclick="openInSystem(${it.id}, false)">系统默认打开</button>
      </div>
    </div>
  `);
  const box = document.getElementById('modalBox');
  if (box && isPhoto) box.classList.add('lb-wide');
  if (it.kind !== 'video') {
    _bindLbMediaEvents();
    if (isPhoto) _preloadAdjacentPhotos(it.id);
  }
}

function jumpPhotoLightbox(fileId) {
  state.photoSelected = new Set([Number(fileId)]);
  if (typeof syncPhotoSelectionDOM === 'function') syncPhotoSelectionDOM();
  openLightbox(fileId);
}

function stepPhotoLightbox(dir) {
  if (state.lightboxPhotoId == null) return;
  const items = (state.photoData && state.photoData.items) || [];
  if (!items.length) return;
  const idx = items.findIndex(x => Number(x.id) === Number(state.lightboxPhotoId));
  if (idx < 0) return;
  const next = items[(idx + dir + items.length) % items.length];
  if (!next) return;
  jumpPhotoLightbox(next.id);
}

function openShortcutsModal() {
  const groups = [
    {
      title: '全局导航',
      rows: [
        ['Ctrl + K', '打开全能命令面板'],
        ['[  /  ]', '折叠或展开左侧栏 / 右侧检查器'],
        ['?', '显示此快捷键指南'],
        ['Esc', '逐层关闭菜单 / 弹窗 / 清空多选'],
      ],
    },
    {
      title: '照片画布',
      rows: [
        ['Space', '快速打开选中项大图预览'],
        ['1 – 9', '一键为选中照片打上对应分类'],
        ['Ctrl + A', '全选当前页照片'],
        ['Ctrl + Z', '撤销上一次手动改类'],
        ['Shift / Ctrl + 点击', '连续区间多选 / 单张反选'],
        ['拖拽卡片到左侧分类', '直接批量归类'],
      ],
    },
    {
      title: '大图灯箱',
      rows: [
        ['← / →', '切换上一张 / 下一张（自动预加载）'],
        ['滚轮 / + / − / 0', '缩放视图 / 复位 100%'],
        ['R', '顺时针旋转 90° 预览'],
        ['F', '在资源管理器中定位原文件'],
      ],
    },
    {
      title: '实况暗房快审',
      rows: [
        ['← / →', '切换上一组 / 下一组实况'],
        ['Enter', '确认并搬进实况目录'],
        ['Backspace', '拆开（不是一对）'],
      ],
    },
  ];
  showModal(`
    <div class="modal-head">
      <div class="modal-title">快捷键一览</div>
      <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
    </div>
    <div class="modal-body">
      <div class="kbd-grid">
        ${groups.map(g => `
          <div class="kbd-group">
            <div class="kbd-group-title">${esc(g.title)}</div>
            ${g.rows.map(([k, d]) => `
              <div class="kbd-row">
                <span>${esc(d)}</span>
                <kbd class="kbd-chip">${esc(k)}</kbd>
              </div>`).join('')}
          </div>`).join('')}
      </div>
    </div>
  `);
}

async function openErrorsModal() {
  try {
    const res = await apiGet('/api/errors?limit=200');
    const rows = (res.items || []).map(it => `
      <div style="display:flex;align-items:center;gap:8px;padding:7px 9px;background:var(--paper);border:1px solid var(--line);border-radius:6px;font-size:12px">
        <span class="badge" style="background:var(--danger-soft);color:var(--danger)">${esc(it.status)}</span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.path)}">${esc(it.path)}</span>
        <button class="btn btn-sm" onclick="openInSystem(${it.id}, true)">定位</button>
      </div>
    `).join('') || `<div class="empty-state"><h3>当前没有异常文件</h3></div>`;
    showModal(`
      <div class="modal-head">
        <div class="modal-title">扫描异常文件（共 ${fmtNum(res.total || 0)} 项）</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body" style="max-height:60vh;overflow-y:auto">${rows}</div>
    `);
  } catch (e) {
    toast('加载异常文件列表失败：' + e.message);
  }
}

async function openInSystem(fileId, openDir) {
  try {
    await apiPost('/api/open-file', { file_id: fileId, dir: Boolean(openDir) });
  } catch (_e) {}
}

async function openPathInSystem(pathStr) {
  try {
    await apiPost('/api/open-file', { path: pathStr, dir: false });
  } catch (_e) {}
}

// ==================== 右侧抽屉：搬动历史 ====================
let _drawerReturnFocus = null;
let _modalReturnFocus = null;

function _getFocusable(container) {
  if (!container) return [];
  const sel = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(container.querySelectorAll(sel)).filter(el => el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden');
}

function _focusFirstIn(container) {
  if (!container) return;
  const list = _getFocusable(container);
  if (list.length) {
    try { list[0].focus(); } catch (_e) {}
  } else {
    container.setAttribute('tabindex', '-1');
    try { container.focus(); } catch (_e) {}
  }
}

function _restoreFocusEl(el) {
  if (el && typeof el.focus === 'function' && document.contains(el)) {
    try { el.focus(); } catch (_e) {}
  }
}

function openDrawer(kind, subTab) {
  const prevFocus = document.activeElement;
  closeDrawers(true);
  _drawerReturnFocus = prevFocus;
  document.getElementById('drawerMask').classList.add('open');
  const drawerEl = document.getElementById('drawer-' + kind);
  drawerEl.classList.add('open');
  requestAnimationFrame(() => _focusFirstIn(drawerEl));
  if (kind === 'history') loadHistory();
  if (kind === 'settings') {
    if (subTab) {
      state.settingTab = subTab;
      document.querySelectorAll('#settingTabs .pill').forEach(p => {
        p.classList.toggle('active', p.dataset.tab === subTab);
      });
    }
    loadSettings();
  }
}

function closeDrawers(skipRestore = false) {
  const wasOpen = document.getElementById('drawerMask')?.classList.contains('open');
  document.getElementById('drawerMask').classList.remove('open');
  document.querySelectorAll('.drawer').forEach(d => d.classList.remove('open'));
  if (!skipRestore && wasOpen) {
    const target = _drawerReturnFocus;
    _drawerReturnFocus = null;
    _restoreFocusEl(target);
  }
}

async function loadHistory(keepExpanded = false) {
  const body = document.getElementById('historyBody');
  if (!keepExpanded) {
    body.innerHTML = `<div class="set-hint">加载中…</div>`;
  }
  try {
    const h = await apiGet('/api/history');
    state.historyData = h;
    if (keepExpanded && state.historyExpanded.size) {
      const ids = Array.from(state.historyExpanded);
      await Promise.all(ids.map(async bid => {
        try {
          const det = await apiGet('/api/history/batch?id=' + encodeURIComponent(bid));
          if (det && det.ok) state.historyDetails.set(bid, det);
        } catch (_e) {}
      }));
    }
    renderHistory(h);
  } catch (e) {
    body.innerHTML = `<div class="err-note">加载历史失败：${esc(e.message)}</div>`;
  }
}

function renderBatchDetailHtml(bid) {
  const det = state.historyDetails.get(bid);
  if (!det) {
    return `<div class="hist-detail"><div class="set-hint">正在加载明细…</div></div>`;
  }
  const groups = det.groups || [];
  if (!groups.length) {
    return `<div class="hist-detail"><div class="set-hint">本批次没有文件明细</div></div>`;
  }
  return `<div class="hist-detail">${groups.map(g => {
    const isRev = g.state === 'reverted';
    const filesHtml = (g.files || []).map(f => {
      const kindTag = f.kind === 'video' ? '视频' : (f.kind === 'photo' ? '照片' : '文件');
      const spec = [f.dims, f.size_text].filter(Boolean).join(' · ');
      const targetName = f.dst_name && f.dst_name !== f.src_name ? ` → ${f.dst_name}` : '';
      return `<div class="hist-file-line">
        <span class="hist-kind">${esc(kindTag)}</span>
        <span class="hist-fname" title="${esc(f.src)} → ${esc(f.dst)}">${esc(f.src_name)}${esc(targetName)}</span>
        <span class="hist-spec">${esc(spec)}</span>
      </div>`;
    }).join('');
    const actionBtn = isRev
      ? `<span class="badge badge-soft">已撤回</span>`
      : (det.kind === 'delete'
          ? `<span class="badge badge-soft">回收站还原</span>`
          : `<button class="btn btn-sm ${g.can_undo ? 'btn-warm' : ''}" ${g.can_undo ? '' : 'disabled'} data-bid="${bid}" data-grp="${esc(g.grp)}" title="${esc(g.undo_reason || '只撤回这一组并恢复对应实况冲突')}" onclick="undoBatchGroupBtn(this)">撤回这组</button>`);
    return `
      <div class="hist-grp ${isRev ? 'reverted' : ''}">
        <div class="hist-grp-head">
          <div class="hist-grp-title">${esc(g.title)}</div>
          ${actionBtn}
        </div>
        <div class="hist-files">${filesHtml}</div>
      </div>`;
  }).join('')}</div>`;
}

function renderHistory(h) {
  const body = document.getElementById('historyBody');
  const topHtml = `
    <div class="set-group">
      <div class="set-row" style="justify-content:space-between">
        <div>
          <div class="set-label">撤回最近一批搬动</div>
          <div class="set-hint">${esc(h.can_undo ? '也可在下方任意批次点「撤回整批」或「展开明细」进行单组撤回' : (h.undo_reason || '暂无可撤回批次'))}</div>
        </div>
        <button class="btn btn-sm ${h.can_undo ? 'btn-warm' : ''}" ${h.can_undo ? '' : 'disabled'} onclick="undoLastBatch()">一键撤回最近批</button>
      </div>
    </div>`;

  const batchesHtml = (h.batches || []).length
    ? h.batches.map(b => {
        const expanded = state.historyExpanded.has(b.id);
        const partialRev = b.status === 'done' && b.reverted_count > 0 && b.done_count > 0;
        const badgeCls = partialRev ? 'badge-warm' : (b.status === 'done' ? 'badge-green' : (b.status === 'reverted' ? 'badge-soft' : 'badge-warm'));
        const progressText = partialRev
          ? `剩余 ${b.done_count} / ${b.total} · 已撤回 ${b.reverted_count}`
          : `完成 ${b.done} / ${b.total}${b.failed ? ` · 失败 ${b.failed}` : ''}`;
        const canShowBatchUndo = (b.kind === 'move' || b.kind === 'stage') && b.status !== 'reverted';
        const grpLabel = b.group_count ? `（${b.group_count} 组）` : '';
        return `
        <div class="set-group">
          <div class="set-row" style="justify-content:space-between">
            <strong>#${b.id} · ${esc(b.kind_name)}</strong>
            <span class="badge ${badgeCls}">${esc(b.status_name)}</span>
          </div>
          <div class="set-hint">${esc(progressText)} · ${esc(b.created_at)}</div>
          ${b.note ? `<div style="font-size:12px;color:var(--mid)">${esc(b.note)}</div>` : ''}
          <div class="set-row" style="justify-content:flex-end;gap:6px;flex-wrap:wrap">
            ${b.group_count ? `<button class="btn btn-sm btn-ghost" onclick="toggleBatchDetail(${b.id})">${expanded ? '收起明细' : `展开明细${grpLabel}`}</button>` : ''}
            ${canShowBatchUndo ? `<button class="btn btn-sm ${b.can_undo ? 'btn-warm' : ''}" ${b.can_undo ? '' : 'disabled'} title="${esc(b.undo_reason || '撤回这一整批搬动')}" onclick="undoBatch(${b.id})">撤回整批</button>` : ''}
            <button class="btn btn-sm btn-ghost" onclick="openBatchReport(${b.id})">导出报告</button>
          </div>
          ${expanded ? renderBatchDetailHtml(b.id) : ''}
        </div>`;
      }).join('')
    : `<div class="empty-state"><h3>还没有搬动记录</h3><p>每次归位或清理重复后，记录都会保存在这里。</p></div>`;

  const issuesHtml = (h.issues || []).length
    ? `<div class="set-group">
         <div class="set-label" style="color:var(--red)">最近失败条目（最多 30 条）</div>
         <div class="tree-box">${esc(h.issues.map(x => `#${x.batch_id} ${x.src} — ${x.note}`).join('\n'))}</div>
       </div>`
    : '';

  body.innerHTML = topHtml + batchesHtml + issuesHtml;
}

async function toggleBatchDetail(bid) {
  if (state.historyExpanded.has(bid)) {
    state.historyExpanded.delete(bid);
    if (state.historyData) renderHistory(state.historyData);
    return;
  }
  state.historyExpanded.add(bid);
  if (state.historyData) renderHistory(state.historyData);
  try {
    const det = await apiGet('/api/history/batch?id=' + encodeURIComponent(bid));
    if (det && det.ok) {
      state.historyDetails.set(bid, det);
      if (state.historyData) renderHistory(state.historyData);
    }
  } catch (e) {
    toast('加载批次明细失败：' + e.message);
  }
}

async function undoLastBatch() {
  try {
    await apiPost('/api/history/undo', {});
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function undoBatch(bid) {
  try {
    await apiPost('/api/history/undo', { batch_id: bid });
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

function undoBatchGroupBtn(btn) {
  if (!btn) return;
  undoBatchGroup(Number(btn.dataset.bid), btn.dataset.grp);
}

async function undoBatchGroup(bid, grp) {
  try {
    await apiPost('/api/history/undo', { batch_id: bid, grp });
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function openBatchReport(bid) {
  try {
    const res = await apiPost('/api/history/report', { batch_id: bid });
    if (res.path) {
      toast('已生成报告：' + res.path);
      await openPathInSystem(res.path);
    }
  } catch (_e) {}
}

// ==================== 右侧抽屉：设置（4 分栏） ====================
function setSettingTab(tab, btn) {
  state.settingTab = tab;
  document.querySelectorAll('#settingTabs .pill').forEach(p => p.classList.remove('active'));
  if (btn) btn.classList.add('active');
  renderSettings();
}

async function loadSettings() {
  try {
    const s = await apiGet('/api/settings');
    state.settings = s;
    if (Array.isArray(s.columns_photos) && s.columns_photos.length) {
      state.photoCols = s.columns_photos;
    }
    renderSettings();
  } catch (e) {
    toast('加载设置失败：' + e.message);
  }
}

function renderSettings() {
  const s = state.settings;
  const el = document.getElementById('settingContent');
  if (!s || !el) return;

  if (state.settingTab === 'dirs') {
    const srcHtml = (s.sources || []).map((x, i) => `
      <div class="set-row" style="justify-content:space-between;padding:6px 8px;background:var(--paper);border-radius:7px;border:1px solid var(--line)">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1" title="${esc(x.path)}">${esc(x.path)}</span>
        <button class="disk-tag" onclick="toggleSrcDisk(${i})">${x.disk === 'ssd' ? '固态' : '机械'}</button>
        <button class="chip-del" onclick="removeSource(${i})">×</button>
      </div>
    `).join('') || `<div class="set-hint">尚未添加来源文件夹</div>`;

    el.innerHTML = `
      <div class="set-group">
        <div class="set-row" style="justify-content:space-between">
          <span class="set-label">来源文件夹</span>
          <button class="btn btn-sm" onclick="addSourceDir()">+ 浏览选择</button>
        </div>
        ${srcHtml}
        <div class="set-row" style="margin-top:4px">
          <input class="set-input" id="setManualSrcInp" placeholder="也可直接粘贴文件夹路径，例如 D:\\照片">
          <button class="btn btn-sm" onclick="addManualSourceDir()">添加</button>
        </div>
      </div>
      <div class="set-group">
        <div class="set-label">整理目标目录</div>
        <div class="set-row">
          <input class="set-input" id="setTargetInp" value="${esc(s.target || '')}" placeholder="例：E:\\照片档案">
          <button class="btn btn-sm" onclick="pickTargetDir()">浏览</button>
        </div>
      </div>
      <div class="set-group">
        <div class="set-label">重复文件处理方式</div>
        <label class="chk-inline"><input type="radio" name="dupAct" value="recycle" ${s.dup_action === 'recycle' ? 'checked' : ''}> 移入 Windows 回收站（推荐，安全可找回）</label>
        <label class="chk-inline"><input type="radio" name="dupAct" value="stage" ${s.dup_action === 'stage' ? 'checked' : ''}> 移入暂存目录（可在历史一键撤回）</label>
        <label class="chk-inline"><input type="radio" name="dupAct" value="delete" ${s.dup_action === 'delete' ? 'checked' : ''}> 永久删除（执行前须手输「删除」确认）</label>
        <div class="set-label" style="margin-top:6px">暂存目录（仅选「移入暂存」时使用）</div>
        <input class="set-input" id="setStagingInp" value="${esc(s.staging_dir || '')}" placeholder="留空则默认 目标目录\\暂存">
      </div>
      <button class="btn btn-primary" onclick="saveSettingsDirs()">保存目录与安全设置</button>
    `;
  } else if (state.settingTab === 'ai') {
    const ol = s.ollama || {};
    const names = new Set((s.engines || []).map(e => e.name));
    (ol.models || []).forEach(m => names.add(m));
    names.add(s.vision_engine);
    const opts = Array.from(names).filter(Boolean).map(n => {
      const meta = (s.engines || []).find(e => e.name === n);
      const label = meta ? `${meta.display} (${n})` : n;
      return `<option value="${esc(n)}" ${n === s.vision_engine ? 'selected' : ''}>${esc(label)}</option>`;
    }).join('');

    const prov = s.vision_provider === 'openai_compat' ? 'openai_compat' : 'ollama';
    const isOai = prov === 'openai_compat';
    el.innerHTML = `
      <div class="set-group">
        <label class="chk-inline">
          <input type="checkbox" id="setVisionOn" ${s.vision_enabled ? 'checked' : ''}>
          <strong>启用 AI 视觉模型分类</strong>
        </label>
        <div class="set-hint">关闭后扫描仍执行零成本硬规则（EXIF 相机 → 拍摄文件，屏幕分辨率 → 截图），其余留在待确认。</div>
      </div>
      <div class="set-group">
        <div class="set-label">模型接口类型</div>
        <select class="set-input" id="setVisionProvider" onchange="onVisionProviderChange(this.value)">
          <option value="ollama" ${!isOai ? 'selected' : ''}>本机 / 局域网 Ollama（推荐本机 qwen3.5:4b）</option>
          <option value="openai_compat" ${isOai ? 'selected' : ''}>OpenAI 兼容接口（LM Studio / llama.cpp / 在线多模态 API）</option>
        </select>

        <div id="setOllamaFields" style="display:${!isOai ? 'flex' : 'none'};flex-direction:column;gap:6px;margin-top:6px">
          <div class="set-label">Ollama 服务地址（支持本机或局域网 IP）</div>
          <input class="set-input" id="setOllamaUrl" value="${esc(s.ollama_url || 'http://127.0.0.1:11434')}" placeholder="http://127.0.0.1:11434 或 http://192.168.1.10:11434">
          <div class="set-label">视觉模型</div>
          <select class="set-input" id="setEngineSel">${opts}</select>
        </div>

        <div id="setOpenAiFields" style="display:${isOai ? 'flex' : 'none'};flex-direction:column;gap:6px;margin-top:6px">
          <div class="set-label">接口地址 (Base URL)</div>
          <input class="set-input" id="setVisionBaseUrl" value="${esc(s.vision_base_url || '')}" placeholder="例：http://127.0.0.1:1234/v1 或 https://api.siliconflow.cn/v1">
          <div class="set-label">视觉模型名称 (Model ID)</div>
          <input class="set-input" id="setOpenAiModel" value="${esc(isOai ? (s.vision_engine || '') : '')}" placeholder="例：qwen2.5-vl-7b-instruct / gpt-4o-mini">
          <div class="set-label">API Key（可选；留空则保持已存密钥，绝不写入日志）</div>
          <input class="set-input" id="setVisionApiKey" type="password" placeholder="${s.vision_api_key_set ? '已配置：' + esc(s.vision_api_key_masked || '****') + '（留空保持不变）' : '本地 LM Studio / llama.cpp 可留空'}">
        </div>

        <div id="visionTestOut" class="${ol.connected ? 'safe-note' : 'err-note'}" style="margin-top:6px">
          ${ol.connected ? `当前已连通：${esc(ol.message || ol.engine)}` : `未连通：${esc(ol.message || '请先检查服务地址或启动模型')}`}
        </div>
        <div class="set-row" style="margin-top:4px">
          <button class="btn" onclick="testVisionProvider()">测试连通性</button>
          <button class="btn btn-primary" style="flex:1" onclick="saveSettingsAi()">保存并应用接口</button>
        </div>
      </div>
      <div class="set-group">
        <div class="set-label">用当前模型重算旧结果</div>
        <div class="set-hint">只重算「待确认」和低置信度的照片，绝不覆盖你手动改过类的结果。</div>
        <button class="btn btn-warm" onclick="runReclassifyPending()">重算待确认与低置信度</button>
      </div>
    `;
  } else if (state.settingTab === 'naming') {
    const st = s.structure || {};
    const catPairs = [['live', '实况'], ...(s.photo_categories || state.photoCategories || []).map(c => [c.key, c.name])];
    const rows = catPairs.map(([k, label]) => `
      <div class="set-row" style="justify-content:space-between">
        <span>${label}</span>
        <select class="select-sm" id="st_${k}">
          <option value="year" ${st[k] === 'year' ? 'selected' : ''}>按年份分文件夹</option>
          <option value="flat" ${st[k] !== 'year' ? 'selected' : ''}>直接平铺</option>
        </select>
      </div>
    `).join('');

    el.innerHTML = `
      <div class="set-group">
        <div class="set-label">实况文件命名模板</div>
        <input class="set-input" id="setTplLive" value="${esc(s.template_live)}">
        <div class="set-hint">预览：<code>${esc(s.sample_live)}</code></div>
        <div class="set-label" style="margin-top:6px">其他照片命名模板</div>
        <input class="set-input" id="setTplOther" value="${esc(s.template_other)}">
        <div class="set-hint">预览：<code>${esc(s.sample_other)}</code></div>
        <div class="set-hint">可用占位符：{拍摄时间} {拍摄日期} {拍摄设备} {分类} {创建时间} {修改时间} {原文件名}</div>
      </div>
      <div class="set-group">
        <div class="set-label">各类目录结构</div>
        ${rows}
        <div class="set-hint" style="margin-top:4px">视频固定归档到 <code>视频\\拍摄视频|录屏|短视频|其他视频\\</code>，直接平铺且始终保留原文件名。</div>
      </div>
      <button class="btn btn-primary" onclick="saveSettingsNaming()">保存命名与结构</button>
    `;
  } else {
    el.innerHTML = `
      <div class="set-group">
        <div class="set-label">工作区切换：加载历史缓存 / 重新开始</div>
        <div class="set-hint">可随时导入旧版历史库或本软件自动留下的快照，或一键清空当前索引重新开始（均绝不触碰原照片/视频文件，操作前自动备份当前状态）。</div>
        <div class="set-row">
          <button class="btn btn-sm btn-primary" onclick="openLoadCacheModal()">加载历史缓存</button>
          <button class="btn btn-sm btn-danger" onclick="openResetModal()">重新开始</button>
        </div>
      </div>
      <div class="set-group">
        <div class="set-label">当前数据目录</div>
        <div class="set-hint" style="word-break:break-all">${esc(s.data_dir)}</div>
        <button class="btn btn-sm" onclick="openDataDir()">打开数据目录</button>
      </div>
      <div class="set-group">
        <div class="set-label">缩略图缓存</div>
        <div class="set-hint">当前占用 ${esc(s.thumbs_size_text)}，清空后浏览时按需重新生成。</div>
        <button class="btn btn-sm" onclick="clearThumbCache()">清空缩略图缓存</button>
      </div>
      <div class="set-group">
        <div class="set-label">仅清空扫描索引（保留手动决定）</div>
        <div class="set-hint">清空文件扫描记录和重复/配对中间缓存，但会保留你的手动改类与实况决定。</div>
        <button class="btn btn-sm" onclick="clearScanCache()">清空扫描缓存</button>
      </div>
    `;
  }
}

async function saveSettingsDirs() {
  const dupAct = document.querySelector('input[name="dupAct"]:checked')?.value || 'recycle';
  const target = (document.getElementById('setTargetInp')?.value || '').trim();
  const staging_dir = (document.getElementById('setStagingInp')?.value || '').trim();
  try {
    const res = await apiPost('/api/settings', { target, dup_action: dupAct, staging_dir });
    state.settings = res.settings;
    toast('已保存目录与安全设置');
    await loadOverview();
    if (state.view === 'dups') await loadDups(state.dupPage);
  } catch (_e) {}
}

function onVisionProviderChange(val) {
  const isOai = val === 'openai_compat';
  const olEl = document.getElementById('setOllamaFields');
  const oaEl = document.getElementById('setOpenAiFields');
  if (olEl) olEl.style.display = isOai ? 'none' : 'flex';
  if (oaEl) oaEl.style.display = isOai ? 'flex' : 'none';
}

async function testVisionProvider() {
  const provider = document.getElementById('setVisionProvider')?.value || 'ollama';
  const out = document.getElementById('visionTestOut');
  if (out) { out.className = 'set-hint'; out.textContent = '正在探测接口连通性…'; }
  const payload = { provider };
  if (provider === 'openai_compat') {
    payload.base_url = (document.getElementById('setVisionBaseUrl')?.value || '').trim();
    payload.model = (document.getElementById('setOpenAiModel')?.value || '').trim();
    const rawKey = (document.getElementById('setVisionApiKey')?.value || '').trim();
    if (rawKey) payload.api_key = rawKey;
  } else {
    payload.ollama_url = (document.getElementById('setOllamaUrl')?.value || '').trim();
  }
  try {
    const res = await apiPost('/api/vision/test', payload, true);
    if (out) {
      out.className = res.ok ? 'safe-note' : 'err-note';
      out.textContent = `${res.ok ? '✓ ' : '✗ '}${res.message || ''}（${res.latency_ms || 0}ms）`;
    }
  } catch (e) {
    if (out) { out.className = 'err-note'; out.textContent = '测试失败：' + e.message; }
  }
}

async function saveSettingsAi() {
  const vision_enabled = Boolean(document.getElementById('setVisionOn')?.checked);
  const vision_provider = document.getElementById('setVisionProvider')?.value || 'ollama';
  const payload = { vision_enabled, vision_provider };
  if (vision_provider === 'openai_compat') {
    payload.vision_base_url = (document.getElementById('setVisionBaseUrl')?.value || '').trim();
    payload.vision_engine = (document.getElementById('setOpenAiModel')?.value || '').trim();
    const rawKey = (document.getElementById('setVisionApiKey')?.value || '').trim();
    if (rawKey) payload.vision_api_key = rawKey;
  } else {
    payload.ollama_url = (document.getElementById('setOllamaUrl')?.value || '').trim();
    payload.vision_engine = document.getElementById('setEngineSel')?.value || '';
  }
  try {
    const res = await apiPost('/api/settings', payload);
    state.settings = res.settings;
    renderSettings();
    await loadOverview();
    toast('已保存视觉模型配置');
  } catch (_e) {}
}

async function runReclassifyPending() {
  try {
    await apiPost('/api/settings/reclassify', {});
    closeDrawers();
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function saveSettingsNaming() {
  const template_live = (document.getElementById('setTplLive')?.value || '').trim();
  const template_other = (document.getElementById('setTplOther')?.value || '').trim();
  const structure = {};
  ['live', ...(state.photoCategories || []).map(c => c.key)].forEach(k => {
    const el = document.getElementById('st_' + k);
    if (el) structure[k] = el.value;
  });
  try {
    const res = await apiPost('/api/settings', { template_live, template_other, structure });
    state.settings = res.settings;
    renderSettings();
    toast('已保存命名模板与目录结构');
  } catch (_e) {}
}

async function openDataDir() {
  if (state.settings && state.settings.data_dir) {
    await openPathInSystem(state.settings.data_dir);
  }
}

async function clearThumbCache() {
  try {
    const res = await apiPost('/api/cache/clear-thumbs', {});
    if (res && res.cache_epoch) state.cacheEpoch = String(res.cache_epoch);
    toast(`已清理 ${res.removed || 0} 个缩略图缓存`);
    await loadSettings();
    await refreshCurrentAndOverview();
  } catch (_e) {}
}

async function clearScanCache() {
  try {
    const res = await apiPost('/api/cache/clear-scan', {});
    if (res && res.cache_epoch) state.cacheEpoch = String(res.cache_epoch);
    toast('已清空扫描缓存（手动决定已保留）');
    await refreshCurrentAndOverview();
  } catch (_e) {}
}

function _clearAllSelections() {
  state.dupSelected.clear();
  state.liveSelected.clear();
  state.photoSelected.clear();
  state.videoSelected.clear();
  state.dupPage = 1;
  state.livePage = 1;
  state.photoPage = 1;
  state.videoPage = 1;
  state.photoClusterMode = false;
  state.photoLastClickId = null;
  state.videoLastClickId = null;
  state.photoBatchOnly = false;
  state.photoPendingRefresh = false;
  state.itemCache.clear();
}

async function openLoadCacheModal() {
  try {
    const res = await apiGet('/api/cache/history-sources');
    const cands = res.candidates || [];
    state.historyCacheCandidates = cands;
    const candHtml = cands.length
      ? cands.map((c, idx) => `
          <label class="check-row" onclick="selectHistoryCacheCard(${idx})">
            <input type="radio" name="histCachePick" ${idx === 0 ? 'checked' : ''} onchange="selectHistoryCacheCard(${idx})">
            <div style="flex:1;min-width:0">
              <div style="font-weight:600">${esc(c.title)}</div>
              <div class="set-hint" style="word-break:break-all">${esc(c.path)}</div>
              <div class="set-hint">文件 ${fmtNum(c.files)} · 已搬 ${fmtNum(c.placed)} · 手动决定 ${fmtNum(c.decisions)} · 缩略图 ${esc(c.thumbs_size_text)} · 更新 ${esc(c.mtime_text)}</div>
            </div>
          </label>
        `).join('')
      : `<div class="set-hint">未自动发现其他历史缓存，你可以点下方「浏览选择」手动指定包含 <code>library.db</code> 的文件夹。</div>`;

    const initPath = cands.length ? cands[0].path : '';
    showModal(`
      <div class="modal-head">
        <div class="modal-title">加载历史缓存</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div class="set-label">已发现的历史缓存与自动快照</div>
        <div class="check-list" style="max-height:220px;overflow-y:auto">${candHtml}</div>
        <div class="set-label">要加载的缓存目录（支持直接选含 library.db 或 data\\library.db 的文件夹）</div>
        <div class="set-row">
          <input class="set-input" id="loadCachePathInp" value="${esc(initPath)}" placeholder="点击右侧浏览或粘贴历史缓存目录路径">
          <button class="btn btn-sm" onclick="pickHistoryCacheDir()">浏览选择</button>
        </div>
        <label class="chk-inline"><input type="checkbox" id="loadCacheCfgChk" checked> 同时载入来源/目标目录、模型与命名设置</label>
        <label class="chk-inline"><input type="checkbox" id="loadCacheThumbChk" checked> 同时复用缩略图缓存（跳过已存在文件）</label>
        <div class="safe-note">安全保障：原历史缓存目录只读复制、绝不修改；导入前会自动把你当前工作区备份到 <code>backups\\</code>，随时可切回。</div>
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">导入后无需重启，界面直接刷新</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" onclick="execLoadHistoryCache()">确认加载</button>
        </div>
      </div>
    `);
  } catch (e) {
    toast('读取历史缓存列表失败：' + e.message);
  }
}

function selectHistoryCacheCard(idx) {
  const c = state.historyCacheCandidates[idx];
  const inp = document.getElementById('loadCachePathInp');
  if (c && inp) inp.value = c.path;
}

async function pickHistoryCacheDir() {
  try {
    const res = await apiPost('/api/pick-folder', { title: '选择包含历史缓存（library.db）的文件夹' });
    if (res.ok === false && res.error) { toast(res.error, 3600); return; }
    if (res.path) {
      const inp = document.getElementById('loadCachePathInp');
      if (inp) inp.value = res.path;
      document.querySelectorAll('input[name="histCachePick"]').forEach(r => r.checked = false);
    }
  } catch (_e) {}
}

async function execLoadHistoryCache() {
  if (state.busyAction) return;
  const path = (document.getElementById('loadCachePathInp')?.value || '').trim();
  if (!path) { toast('请先选择或输入历史缓存目录'); return; }
  const load_config = Boolean(document.getElementById('loadCacheCfgChk')?.checked);
  const load_thumbs = Boolean(document.getElementById('loadCacheThumbChk')?.checked);
  state.busyAction = true;
  try {
    const res = await apiPost('/api/cache/load', { path, load_config, load_thumbs });
    if (res && res.cache_epoch) state.cacheEpoch = String(res.cache_epoch);
    _clearAllSelections();
    closeModal();
    closeDrawers();
    await loadSettings();
    goView('overview');
    const thumbNote = res.thumbs_async ? '，缩略图正在后台补齐' : (res.thumbs_copied ? `，复用 ${res.thumbs_copied} 张缩略图` : '');
    toast(`已加载历史缓存：${fmtNum(res.files)} 条文件记录、${fmtNum(res.decisions)} 条手动决定${thumbNote}`, 4200);
  } catch (_e) {}
  finally { state.busyAction = false; }
}

function openResetModal() {
  const total = (state.overview && state.overview.progress && state.overview.progress.total) || 0;
  showModal(`
    <div class="modal-head">
      <div class="modal-title">重新开始（清空当前工作区）</div>
      <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
    </div>
    <div class="modal-body">
      <div>将清空当前扫描索引、重复组、实况配对、分类标签与历史记录（当前库共 <strong>${fmtNum(total)}</strong> 条记录），回到干净初始状态。</div>
      <label class="chk-inline"><input type="checkbox" id="resetKeepSettingsChk"> 保留当前来源/目标目录与模型设置（只清空扫描库）</label>
      <label class="chk-inline"><input type="checkbox" id="resetClearThumbsChk"> 同时清空缩略图缓存（不勾则保留，下次重扫更快）</label>
      <div class="safe-note">安全保障：<strong>绝对不会删除、移动或改动你硬盘里的任何照片和视频原文件</strong>。重置前会自动在 <code>backups\\</code> 留存一份当前快照，后悔可随时点「加载历史缓存」找回。</div>
    </div>
    <div class="modal-foot">
      <span style="font-size:12px;color:var(--dim)">仅重置软件自身数据库与状态</span>
      <div style="display:flex;gap:8px">
        <button class="btn" onclick="closeModal()">取消</button>
        <button class="btn btn-danger" onclick="execResetWorkspace()">确认重新开始</button>
      </div>
    </div>
  `);
}

async function execResetWorkspace() {
  if (state.busyAction) return;
  const keep_settings = Boolean(document.getElementById('resetKeepSettingsChk')?.checked);
  const clear_thumbs = Boolean(document.getElementById('resetClearThumbsChk')?.checked);
  state.busyAction = true;
  try {
    const res = await apiPost('/api/cache/reset', { keep_settings, clear_thumbs });
    if (res && res.cache_epoch) state.cacheEpoch = String(res.cache_epoch);
    _clearAllSelections();
    closeModal();
    closeDrawers();
    await loadSettings();
    goView('overview');
    toast(res.backup_dir ? '已重新开始（原进度已自动备份，可随时通过「加载历史缓存」恢复）' : '已重新开始，当前工作区已清空', 4200);
  } catch (_e) {}
  finally { state.busyAction = false; }
}

// ==================== 统一弹窗与规则帮助 ====================
function showModal(html) {
  const mask = document.getElementById('modalMask');
  const box = document.getElementById('modalBox');
  if (!mask.classList.contains('open')) {
    _modalReturnFocus = document.activeElement;
  }
  box.innerHTML = html;
  mask.classList.add('open');
  requestAnimationFrame(() => _focusFirstIn(box));
}

function closeModal() {
  state.lightboxPhotoId = null;
  if (typeof _stopPullPolling === 'function') _stopPullPolling();
  const prevStage = document.getElementById('lbMediaStage');
  if (prevStage && typeof prevStage._lbCleanup === 'function') prevStage._lbCleanup();
  const box = document.getElementById('modalBox');
  const vid = box ? box.querySelector('video') : null;
  if (vid) { try { vid.pause(); } catch (_e) {} }
  const wasOpen = document.getElementById('modalMask')?.classList.contains('open');
  document.getElementById('modalMask').classList.remove('open');
  if (box) { box.classList.remove('lb-wide'); box.innerHTML = ''; }
  if (wasOpen) {
    const target = _modalReturnFocus;
    _modalReturnFocus = null;
    _restoreFocusEl(target);
  }
}

function showHelp(kind) {
  const map = {
    dup: {
      title: '重复文件判定与保留规则',
      body: `
        <p>1. <strong>绝对严谨</strong>：必须文件大小一致 + 首尾校验一致 + 全文件 SHA-256 哈希完全一致才算重复，绝不做模糊相似删除。</p>
        <p>2. <strong>默认保留优先级</strong>：同在整理目标盘的优先 → 固态盘优先 → 路径更短优先。你可以在任意一组里点「改留这个」覆盖。</p>
        <p>3. <strong>安全删除</strong>：默认移入 Windows 回收站；也可在设置里改成移入暂存目录或永久删除（须手输「删除」确认）。</p>`,
    },
    live: {
      title: '动态照片配对依据',
      body: `
        <p>1. <strong>百分百确信</strong>：苹果 EXIF / QuickTime 实况内容编号一致，或安卓 JPG 尾部内嵌 MP4 的单文件动图。</p>
        <p>2. <strong>证据充分</strong>：同目录同名、拍摄时间相近、视频短于 6 秒且首帧画面吻合。</p>
        <p>3. <strong>拆开释放</strong>：点「不是一对（拆开）」后，照片自动回到照片分类页，视频回到视频分类页，绝不丢失。</p>`,
    },
    photo: {
      title: '照片四分类规则',
      body: `
        <p>1. <strong>零成本硬规则（扫描必跑）</strong>：带相机型号 EXIF → 拍摄文件；匹配常见手机/电脑屏幕分辨率且无相机 EXIF → 截图。</p>
        <p>2. <strong>本机 AI 渐进识别</strong>：其余待确认照片交由本机 Ollama 视觉模型每 100 张分批落库，可随时暂停、停止，边识别边搬动已确认照片。</p>
        <p>3. <strong>手动决定最高优先</strong>：你改过的类会按内容哈希永久记住，后续重新扫描或重跑模型绝不覆盖。</p>`,
    },
    video: {
      title: '视频整理规则',
      body: `
        <p>1. <strong>自动排除实况</strong>：属于活跃动态照片的配套短视频不会出现在这里，避免误拆实况。</p>
        <p>2. <strong>抽三帧拼图分析</strong>：对未分析视频抽取 10% / 50% / 90% 三帧拼图交给本机视觉模型，分为拍摄视频、录屏、短视频、其他视频四类。</p>
        <p>3. <strong>目录与命名</strong>：归档到 <code>视频\\类别名\\</code> 平铺不按年，始终保留原文件名（撞名加 _1、_2）。</p>`,
    },
  };
  const h = map[kind] || map.photo;
  showModal(`
    <div class="modal-head">
      <div class="modal-title">${h.title}</div>
      <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
    </div>
    <div class="modal-body" style="line-height:1.8;color:var(--muted)">${h.body}</div>
    <div class="modal-foot">
      <span></span>
      <button class="btn btn-primary" onclick="closeModal()">知道了</button>
    </div>
  `);
}

