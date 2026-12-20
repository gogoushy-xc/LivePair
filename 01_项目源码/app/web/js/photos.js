// Livepair v4 Eagle Craft 前端模块：photos.js
// 完整集成：自定义分类树 / 拖拽归类 / 拉框自动滚屏多选 / 单击收缩 / 3档跨页选择 / 右键菜单 / 右侧检查器 / Ctrl+Z 撤销
const debouncedLoadPhotos = debounce(() => loadPhotos(1), 260);

function setPhotoThumbSize(val) {
  const n = Math.max(132, Math.min(290, Number(val) || 192));
  document.documentElement.style.setProperty('--thumb-size', n + 'px');
  try { localStorage.setItem('lp_thumb_size', String(n)); } catch (_e) {}
}

function renderSidebarCategories() {
  const host = document.getElementById('sidebarCatList');
  if (!host) return;
  const counts = (state.photoData && state.photoData.counts) || {};
  const cats = state.photoCategories || [];
  const activeKey = state.view === 'photos' ? state.photoCat : '';

  const unconfActive = activeKey === 'unconfirmed' ? ' active' : '';
  const allActive = activeKey === 'all' ? ' active' : '';

  const itemsHtml = [
    `<button class="cat-nav-item${unconfActive}" onclick="jumpPhotoCat('unconfirmed')">
      ${getCatSketchIcon('unconfirmed')}
      <span class="nav-label">待整理</span>
      <span class="nav-badge" id="sb-cnt-unconfirmed">${fmtNum(counts.unconfirmed || 0)}</span>
    </button>`,
    `<button class="cat-nav-item${allActive}" onclick="jumpPhotoCat('all')">
      ${getCatSketchIcon('all')}
      <span class="nav-label">全部</span>
      <span class="nav-badge" id="sb-cnt-all">${fmtNum(counts.all || 0)}</span>
    </button>`,
    ...cats.map(c => {
      const dis = c.enabled === false;
      const act = activeKey === c.key ? ' active' : '';
      return `
        <button class="cat-nav-item${act}${dis ? ' disabled-cat' : ''}" data-cat-drop="${esc(c.key)}" onclick="jumpPhotoCat('${esc(c.key)}')" ondblclick="startInlineRenameSidebarCat(event, '${esc(c.key)}')">
          ${getCatSketchIcon(c.key)}
          <span class="nav-label" id="sb-lbl-${esc(c.key)}" title="${esc(c.prompt || c.name)}">${esc(c.name)}${dis ? '（停用）' : ''}</span>
          <span class="nav-badge" id="sb-cnt-${esc(c.key)}">${fmtNum(counts[c.key] || 0)}</span>
        </button>`;
    }),
  ].join('');
  host.innerHTML = itemsHtml;
  if (typeof syncSidebarRail === 'function') requestAnimationFrame(syncSidebarRail);
}

function jumpPhotoCat(cat) {
  state.photoCat = cat;
  state.photoBatchOnly = false;
  state.photoSelected.clear();
  if (state.view !== 'photos') {
    goView('photos');
  } else {
    renderSidebarCategories();
    loadPhotos(1);
  }
}

function setPhotoCat(cat, btn) {
  state.photoCat = cat;
  state.photoBatchOnly = false;
  if (btn) btn.classList.add('active');
  state.photoSelected.clear();
  if (state.photoClusterMode && cat !== 'unconfirmed') {
    state.photoClusterMode = false;
    const clBtn = document.getElementById('clusterToggleBtn');
    if (clBtn) clBtn.classList.remove('btn-primary');
  }
  renderSidebarCategories();
  loadPhotos(1);
}

function renderPhotoQuickCats() {
  const host = document.getElementById('photoQuickCats');
  if (!host) return;
  const cats = getEnabledPhotoCats();
  host.innerHTML = cats.map((c, idx) => `
    <button class="batch-chip" onclick="relabelPhotos('${esc(c.key)}')">
      <span class="cat-dot" style="background:${esc(c.color || '#3B82F6')};width:6px;height:6px"></span>
      <span>${idx < 9 ? `${idx + 1} ` : ''}${esc(c.name)}</span>
    </button>
  `).join('');
}

function togglePhotoOrder() {
  state.photoOrder = state.photoOrder === 'desc' ? 'asc' : 'desc';
  const btn = document.getElementById('photoOrderBtn');
  if (btn) btn.textContent = state.photoOrder === 'desc' ? '↓ 降序' : '↑ 升序';
  loadPhotos(1);
}

function setPhotoMode(mode) {
  state.photoMode = mode;
  state.photoClusterMode = false;
  const clBtn = document.getElementById('clusterToggleBtn');
  if (clBtn) clBtn.classList.remove('btn-primary');
  document.getElementById('pvGridBtn')?.classList.toggle('active', mode === 'grid');
  document.getElementById('pvTableBtn')?.classList.toggle('active', mode === 'table');
  const colWrap = document.getElementById('photoColWrap');
  if (colWrap) colWrap.style.display = mode === 'table' ? 'block' : 'none';
  renderPhotos();
}

async function toggleClusterMode() {
  state.photoClusterMode = !state.photoClusterMode;
  document.getElementById('clusterToggleBtn')?.classList.toggle('btn-primary', state.photoClusterMode);
  if (state.photoClusterMode) {
    try {
      const res = await apiGet('/api/photos/clusters');
      state.photoClusters = res.clusters || [];
      renderPhotos();
    } catch (e) {
      toast('获取特征聚组失败：' + e.message);
    }
  } else {
    renderPhotos();
  }
}

function toggleBatchOnly() {
  state.photoBatchOnly = !state.photoBatchOnly;
  renderTaskBars(state.tasks);
  loadPhotos(1);
}

function applyPendingPhotoRefresh() {
  state.photoPendingRefresh = false;
  renderTaskBars(state.tasks);
  loadPhotos(state.photoPage);
}

function setPhotoFacet(kind, val) {
  const v = String(val || '').trim();
  if (kind === 'year') state.photoYear = v;
  else if (kind === 'device') state.photoDevice = v;
  else if (kind === 'ext') state.photoExt = v;
  loadPhotos(1);
}

function resetPhotoFacets() {
  state.photoYear = '';
  state.photoDevice = '';
  state.photoExt = '';
  const y = document.getElementById('photoYearSel');
  const d = document.getElementById('photoDeviceSel');
  const e = document.getElementById('photoExtSel');
  if (y) y.value = '';
  if (d) d.value = '';
  if (e) e.value = '';
  loadPhotos(1);
}

function renderPhotoFacets() {
  const facets = (state.photoData && state.photoData.facets) || {};
  const fillSelect = (elId, list, curVal, placeholder, emptyLabel, labelFn) => {
    const el = document.getElementById(elId);
    if (!el) return;
    const arr = Array.isArray(list) ? list : [];
    const hasCur = curVal && !arr.some(x => x.value === curVal);
    const isEmpty = arr.length === 0 && !curVal;
    const opts = isEmpty
      ? [`<option value="">${emptyLabel}</option>`]
      : [
          `<option value="">${placeholder}</option>`,
          ...(hasCur ? [`<option value="${esc(curVal)}" selected>${esc(labelFn ? labelFn(curVal) : curVal)}</option>`] : []),
          ...arr.map(x => `<option value="${esc(x.value)}"${x.value === curVal ? ' selected' : ''}>${esc(labelFn ? labelFn(x.value) : x.value)} (${fmtNum(x.count)})</option>`),
        ];
    el.innerHTML = opts.join('');
    el.disabled = isEmpty;
    el.classList.toggle('facet-active', Boolean(curVal));
    el.style.display = '';
  };
  fillSelect('photoYearSel', facets.years, state.photoYear, '全部年份', '暂无年份', v => v + ' 年');
  fillSelect('photoDeviceSel', facets.devices, state.photoDevice, '全部设备', '暂无设备', null);
  fillSelect('photoExtSel', facets.exts, state.photoExt, '全部格式', '暂无格式', v => v.replace(/^\./, '').toUpperCase());
  const activeCount = [state.photoYear, state.photoDevice, state.photoExt].filter(Boolean).length;
  const resetBtn = document.getElementById('photoFacetReset');
  if (resetBtn) {
    resetBtn.style.display = activeCount > 0 ? 'inline-flex' : 'none';
  }
  const fltBtn = document.getElementById('photoFilterBtn');
  if (fltBtn) fltBtn.classList.toggle('active', activeCount > 0);
  const fltBadge = document.getElementById('photoFilterCount');
  if (fltBadge) {
    fltBadge.textContent = String(activeCount);
    fltBadge.classList.toggle('show', activeCount > 0);
  }
}

function togglePhotoFilterPop(ev) {
  ev.stopPropagation();
  const pop = document.getElementById('photoFilterPop');
  if (!pop) return;
  const wasOpen = pop.classList.contains('open');
  closeAllPopovers();
  if (!wasOpen) pop.classList.add('open');
}

async function loadPhotos(page = 1) {
  const reqId = ++state.photoReqSeq;
  state.photoPage = page;
  state.photoPendingRefresh = false;
  if (state.photoBatchOnly && state.tasks.ai && state.tasks.ai.media && state.tasks.ai.media !== 'photo') {
    state.photoBatchOnly = false;
  }
  renderTaskBars(state.tasks);
  const q = (document.getElementById('photoSearch')?.value || '').trim();
  const sort = document.getElementById('photoSort')?.value || 'taken';
  try {
    const qs = new URLSearchParams({
      cat: state.photoCat,
      q,
      sort,
      order: state.photoOrder,
      batch_only: state.photoBatchOnly ? '1' : '0',
      year: state.photoYear || '',
      device: state.photoDevice || '',
      ext: state.photoExt || '',
      page: String(page),
      page_size: '60',
    });
    const data = await apiGet('/api/photos?' + qs.toString());
    if (reqId !== state.photoReqSeq) return;
    if (Array.isArray(data.categories)) syncPhotoCategories(data.categories);
    state.photoPage = data.page || 1;
    state.photoData = data;
    _pruneSet(state.photoSelected, data.all_ids);
    if (state.photoClusterMode) {
      const cl = await apiGet('/api/photos/clusters');
      if (reqId !== state.photoReqSeq) return;
      state.photoClusters = cl.clusters || [];
      state.photoClusters.forEach(c => (c.samples || []).forEach(cacheMeta));
    }
    renderPhotos();
  } catch (e) {
    if (reqId === state.photoReqSeq) toast('加载照片列表失败：' + e.message);
  }
}

function renderPhotos() {
  const d = state.photoData;
  renderPhotoFacets();
  renderSidebarCategories();
  renderPhotoQuickCats();

  const body = document.getElementById('photoBody');
  const pager = document.getElementById('photoPager');
  if (!body || !pager) return;

  if (state.photoClusterMode) {
    pager.innerHTML = '';
    const cats = getEnabledPhotoCats();
    if (!state.photoClusters.length) {
      body.innerHTML = `<div class="empty-state"><h3>没有待确认照片可聚组</h3><p>全部待确认照片已经有了明确分类。</p></div>`;
    } else {
      body.innerHTML = `<div class="cluster-grid">` + state.photoClusters.map((c, idx) => `
        <div class="cluster-card">
          <div class="cluster-thumbs">
            ${(c.sample_ids || []).map(sid => `
              <div class="cluster-mini" onclick="openLightbox(${sid})" style="cursor:zoom-in">
                <img class="thumb-img" src="${thumbUrl(sid)}" decoding="async" alt="">
              </div>`).join('')}
          </div>
          <div style="margin-bottom:8px">
            <div style="font-weight:600;font-size:12.5px">${esc(c.folder)} · ${esc(c.size_bucket)}（${fmtNum(c.count)} 张）</div>
            <div style="font-size:11.5px;color:var(--muted)">${esc(c.description)}</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${cats.map(cat => `<button class="btn btn-sm" onclick="applyCluster(${idx}, '${esc(cat.key)}')">全标${esc(cat.name)}</button>`).join('')}
          </div>
        </div>
      `).join('') + `</div>`;
    }
    syncPhotoSelectionDOM();
    return;
  }

  if (!d.items.length) {
    body.innerHTML = `<div class="empty-state"><h3>当前筛选下没有照片</h3><p>${state.photoBatchOnly ? '点上方「退出只看本批」可看全部照片。' : '可以切换分类、清空搜索词，或回总览扫描来源文件夹。'}</p></div>`;
    pager.innerHTML = '';
    syncPhotoSelectionDOM();
    return;
  }

  d.items.forEach(cacheMeta);

  if (state.photoMode === 'grid') {
    body.innerHTML = `<div class="photo-grid" id="photoGridEl">` + d.items.map(it => {
      const sel = state.photoSelected.has(it.id);
      const cat = getPhotoCat(it.label);
      const isUnconf = it.label === 'unconfirmed';
      const srcTag = it.source === 'exif' ? 'EXIF' : (it.source === 'rule' ? '规则' : (it.source === 'ai' ? 'AI' : (it.source === 'manual' ? '手动' : (isUnconf ? '待确认' : ''))));
      return `
        <div class="p-card ${sel ? 'selected' : ''} ${isUnconf ? 'is-unconfirmed' : ''}" data-photo-id="${it.id}">
          <div class="p-img">
            <img class="thumb-img" src="${thumbUrl(it.id)}" decoding="async" alt="" draggable="false">
            <div class="p-check" data-check-id="${it.id}">✓</div>
            ${srcTag ? `<span class="p-src-pill ${isUnconf ? 'warn' : ''}">${esc(srcTag)}</span>` : ''}
          </div>
          <div class="p-body">
            <div class="p-name" title="${esc(it.name)}">${esc(it.name)}</div>
            <div class="p-why">
              <span class="p-cat-inline ${isUnconf ? 'is-warn' : ''}">
                <span class="cat-dot" style="background:${isUnconf ? 'var(--warm)' : esc(cat.color || '#8D9380')};width:6px;height:6px"></span>
                ${esc(it.label_name || cat.name)}
              </span>
              <span class="p-size-inline">${esc(it.size_text || '')}</span>
            </div>
          </div>
        </div>`;
    }).join('') + `</div>`;
    bindPhotoGridInteractions();
  } else {
    const visibleCols = PHOTO_COL_DEFS.filter(c => state.photoCols.includes(c.key));
    const headHtml = visibleCols.map(c => {
      const click = c.sort ? `onclick="sortPhotoBy('${c.sort}')"` : '';
      const activeSort = document.getElementById('photoSort')?.value === c.sort;
      const mark = activeSort ? (state.photoOrder === 'desc' ? ' ↓' : ' ↑') : '';
      return `<th ${click}>${esc(c.label)}${mark}</th>`;
    }).join('');
    const rowsHtml = d.items.map(it => {
      const sel = state.photoSelected.has(it.id);
      const cat = getPhotoCat(it.label);
      const cells = visibleCols.map(c => {
        if (c.key === 'label_name') {
          return `<td><span class="p-cat-inline"><span class="cat-dot" style="background:${esc(cat.color || '#666B75')};width:6px;height:6px"></span>${esc(it.label_name || cat.name)}</span></td>`;
        }
        return `<td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it[c.key])}">${esc(it[c.key] || '—')}</td>`;
      }).join('');
      return `
        <tr class="${sel ? 'selected' : ''}" data-photo-id="${it.id}" onclick="clickPhotoRow(${it.id}, event)" oncontextmenu="openPhotoContextMenu(event, ${it.id})">
          <td><input type="checkbox" ${sel ? 'checked' : ''} onclick="event.stopPropagation();togglePhotoSingle(${it.id})"></td>
          <td><div class="td-thumb" onclick="event.stopPropagation();openLightbox(${it.id})"><img class="thumb-img" src="${thumbUrl(it.id)}" decoding="async" alt=""></div></td>
          <td style="font-weight:500;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.path)}">${esc(it.name)}</td>
          ${cells}
        </tr>`;
    }).join('');
    body.innerHTML = `
      <div class="data-table-wrap">
        <table class="dt">
          <thead><tr><th style="width:32px"></th><th style="width:60px">预览</th><th onclick="sortPhotoBy('name')">文件名</th>${headHtml}</tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>`;
  }

  renderPager('photoPager', d.page, d.page_size, d.total, p => loadPhotos(p));
  syncPhotoSelectionDOM();
}

/* 非破坏性选中态同步（零整页重建 DOM） */
function syncPhotoSelectionDOM() {
  document.querySelectorAll('[data-photo-id]').forEach(el => {
    const id = Number(el.dataset.photoId);
    const on = state.photoSelected.has(id);
    el.classList.toggle('selected', on);
    const cb = el.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = on;
  });
  updatePhotoDock();
  renderPhotoInspector();
}

/* 卡片事件绑定：支持单击收缩(Hardening #4)、Shift连选、Ctrl复选、拖拽到左侧分类、双击速览、右键菜单 */
function bindPhotoGridInteractions() {
  const items = state.photoData.items || [];
  document.querySelectorAll('#photoGridEl .p-card').forEach(card => {
    const id = Number(card.dataset.photoId);

    card.addEventListener('mousedown', e => {
      if (e.button === 2) {
        if (!state.photoSelected.has(id)) {
          state.photoSelected = new Set([id]);
          state.photoLastClickId = id;
          syncPhotoSelectionDOM();
        }
        return;
      }
      if (e.button !== 0) return;

      const isCheck = Boolean(e.target.closest('.p-check'));
      if (isCheck || e.ctrlKey || e.metaKey) {
        if (state.photoSelected.has(id)) state.photoSelected.delete(id);
        else state.photoSelected.add(id);
        state.photoLastClickId = id;
        syncPhotoSelectionDOM();
        return;
      }
      if (e.shiftKey && state.photoLastClickId != null) {
        const ids = items.map(x => x.id);
        const a = ids.indexOf(state.photoLastClickId);
        const b = ids.indexOf(id);
        if (a >= 0 && b >= 0) {
          const [lo, hi] = a < b ? [a, b] : [b, a];
          for (let i = lo; i <= hi; i++) state.photoSelected.add(ids[i]);
          syncPhotoSelectionDOM();
          return;
        }
      }

      const wasAlreadySelected = state.photoSelected.has(id) && state.photoSelected.size > 1;
      if (!state.photoSelected.has(id)) {
        state.photoSelected = new Set([id]);
        state.photoLastClickId = id;
        syncPhotoSelectionDOM();
      }
      startPhotoDragToSidebar(e, id, wasAlreadySelected);
    });

    card.addEventListener('dblclick', () => openLightbox(id));
    card.addEventListener('contextmenu', e => openPhotoContextMenu(e, id));
  });
}

function startPhotoDragToSidebar(downEvent, id, collapseOnClick) {
  const startX = downEvent.clientX, startY = downEvent.clientY;
  let dragging = false;
  let hoveredDrop = null;

  function onMove(e) {
    if (!dragging && Math.hypot(e.clientX - startX, e.clientY - startY) > 7) {
      dragging = true;
      const ghost = document.getElementById('dragGhost');
      if (ghost) {
        ghost.textContent = `归类 ${state.photoSelected.size} 张照片`;
        ghost.style.display = 'block';
      }
      document.querySelectorAll('#photoGridEl .p-card.selected').forEach(c => c.classList.add('dragging'));
    }
    if (!dragging) return;
    const ghost = document.getElementById('dragGhost');
    if (ghost) {
      ghost.style.left = (e.clientX + 14) + 'px';
      ghost.style.top = (e.clientY + 12) + 'px';
    }
    const el = document.elementFromPoint(e.clientX, e.clientY);
    const dropItem = el ? el.closest('.cat-nav-item[data-cat-drop]') : null;
    if (hoveredDrop && hoveredDrop !== dropItem) hoveredDrop.classList.remove('drop-target');
    hoveredDrop = dropItem;
    if (hoveredDrop) hoveredDrop.classList.add('drop-target');
  }

  function onUp() {
    window.removeEventListener('mousemove', onMove);
    window.removeEventListener('mouseup', onUp);
    if (!dragging) {
      // Hardening #4: 多选状态下单击其中一张（未拖动），松手时收缩为单选该张
      if (collapseOnClick) {
        state.photoSelected = new Set([id]);
        state.photoLastClickId = id;
        syncPhotoSelectionDOM();
      }
      return;
    }
    const ghost = document.getElementById('dragGhost');
    if (ghost) ghost.style.display = 'none';
    document.querySelectorAll('#photoGridEl .p-card.dragging').forEach(c => c.classList.remove('dragging'));
    if (hoveredDrop) {
      const catKey = hoveredDrop.dataset.catDrop;
      hoveredDrop.classList.remove('drop-target');
      if (catKey) relabelPhotos(catKey);
    }
  }

  window.addEventListener('mousemove', onMove);
  window.addEventListener('mouseup', onUp);
}

/* 画布空白处拉框多选 + 边缘平滑自动滚屏 (Hardening #3) */
(function initPhotoMarquee() {
  let mq = null;
  let autoScrollRaf = null;

  function applyMarqueeRect(curX, curY) {
    if (!mq) return;
    const x1 = Math.min(mq.startX, curX);
    const y1 = Math.min(mq.startY, curY);
    const x2 = Math.max(mq.startX, curX);
    const y2 = Math.max(mq.startY, curY);
    const box = document.getElementById('marqueeBox');
    if (box) {
      box.style.left = x1 + 'px';
      box.style.top = y1 + 'px';
      box.style.width = (x2 - x1) + 'px';
      box.style.height = (y2 - y1) + 'px';
    }
    const next = new Set(mq.baseSel);
    document.querySelectorAll('#photoGridEl .p-card').forEach(card => {
      const r = card.getBoundingClientRect();
      if (!(r.right < x1 || r.left > x2 || r.bottom < y1 || r.top > y2)) {
        next.add(Number(card.dataset.photoId));
      }
    });
    state.photoSelected = next;
    syncPhotoSelectionDOM();
  }

  function stepAutoScroll() {
    if (!mq) return;
    const scroller = document.getElementById('photoCanvasScroll');
    if (scroller) {
      const rect = scroller.getBoundingClientRect();
      const edge = 42;
      let delta = 0;
      if (mq.lastY < rect.top + edge) delta = -12;
      else if (mq.lastY > rect.bottom - edge) delta = 12;
      if (delta !== 0) {
        scroller.scrollTop += delta;
        mq.startY -= delta;
        applyMarqueeRect(mq.lastX, mq.lastY);
      }
    }
    autoScrollRaf = requestAnimationFrame(stepAutoScroll);
  }

  document.addEventListener('mousedown', e => {
    if (state.view !== 'photos' || state.photoMode !== 'grid' || state.photoClusterMode) return;
    if (e.button !== 0) return;
    const scroller = document.getElementById('photoCanvasScroll');
    if (!scroller || !scroller.contains(e.target)) return;
    if (e.target.closest('.p-card') || e.target.closest('.pager') || e.target.closest('button')) return;

    closeAllPopovers();
    const additive = e.ctrlKey || e.metaKey || e.shiftKey;
    const baseSel = additive ? new Set(state.photoSelected) : new Set();
    if (!additive) {
      state.photoSelected.clear();
      syncPhotoSelectionDOM();
    }
    mq = { startX: e.clientX, startY: e.clientY, lastX: e.clientX, lastY: e.clientY, baseSel };
    const box = document.getElementById('marqueeBox');
    if (box) {
      box.style.left = e.clientX + 'px';
      box.style.top = e.clientY + 'px';
      box.style.width = '0px';
      box.style.height = '0px';
      box.style.display = 'block';
    }
    cancelAnimationFrame(autoScrollRaf);
    autoScrollRaf = requestAnimationFrame(stepAutoScroll);
  });

  window.addEventListener('mousemove', e => {
    if (!mq) return;
    mq.lastX = e.clientX;
    mq.lastY = e.clientY;
    applyMarqueeRect(e.clientX, e.clientY);
  });

  window.addEventListener('mouseup', () => {
    if (!mq) return;
    mq = null;
    cancelAnimationFrame(autoScrollRaf);
    const box = document.getElementById('marqueeBox');
    if (box) box.style.display = 'none';
  });
})();

function clickPhotoRow(id, ev) {
  if (ev && (ev.ctrlKey || ev.metaKey)) {
    togglePhotoSingle(id);
    return;
  }
  state.photoSelected = new Set([id]);
  state.photoLastClickId = id;
  syncPhotoSelectionDOM();
}

function togglePhotoSingle(id) {
  if (state.photoSelected.has(id)) state.photoSelected.delete(id);
  else state.photoSelected.add(id);
  state.photoLastClickId = id;
  syncPhotoSelectionDOM();
}

/* ==================== 右侧检查器 ==================== */
function renderPhotoInspector() {
  const insp = document.getElementById('photoInspector');
  if (!insp) return;
  const ids = Array.from(state.photoSelected);
  const cats = getEnabledPhotoCats();

  if (ids.length === 0 || ids.length > 1) {
    insp.innerHTML = ids.length > 1
      ? `<div class="insp-sec"><div style="color:var(--muted);font-size:12px">已选中 ${fmtNum(ids.length)} 张照片，请在底部操作栏批量归类或按 1–9 快捷键</div></div>`
      : '<div class="insp-sec"><div style="color:var(--dim);font-size:12px">未选择照片</div></div>';
    insp.classList.add('collapsed');
    return;
  }
  if (!state.inspectorUserCollapsed) {
    insp.classList.remove('collapsed');
  }

  const it = state.itemCache.get(ids[0]);
  if (!it) {
    insp.innerHTML = `<div class="insp-sec"><div style="color:var(--muted);font-size:12px">已选中 1 张跨页照片</div></div>`;
    return;
  }

  insp.innerHTML = `
    <div class="insp-sec">
      <div class="insp-preview" onclick="openLightbox(${it.id})" title="点击或按 Space 速览原图">
        <img src="${thumbUrl(it.id)}" alt="">
      </div>
      <div style="font-size:12.5px;font-weight:600;word-break:break-all;margin-bottom:3px">${esc(it.name)}</div>
      <div style="font-size:11px;font-family:var(--font-mono);color:var(--dim)">${esc(it.dims || '—')} · ${esc(it.size_text || '—')}</div>
    </div>
    <div class="insp-sec">
      <div class="insp-label"><span>照片分类</span><span style="font-family:var(--font-mono)">1–9 秒标</span></div>
      <div class="cat-pill-grid">
        ${cats.map((c, i) => `
          <button class="cat-pill ${it.label === c.key ? 'active' : ''}" onclick="relabelPhotos('${esc(c.key)}')">
            <span class="cat-dot" style="background:${esc(c.color || '#3B82F6')};width:6px;height:6px"></span>
            <span>${esc(c.name)}</span>
            ${i < 9 ? `<kbd>${i + 1}</kbd>` : ''}
          </button>`).join('')}
      </div>
    </div>
    <div class="insp-sec">
      <div class="insp-label">识别依据</div>
      <div style="font-size:11.5px;color:var(--muted);background:var(--bg-input);border:1px solid var(--line);padding:7px 9px;border-radius:6px;word-break:break-all">
        ${esc(it.evidence || '尚未分析')}
      </div>
    </div>
    <div class="insp-sec">
      <div class="insp-label">拍摄与文件信息</div>
      <div class="exif-grid">
        <span class="exif-k">拍摄设备</span><span class="exif-v" title="${esc(it.device)}">${esc(it.device || '—')}</span>
        <span class="exif-k">拍摄时间</span><span class="exif-v">${esc(it.taken_at || '—')}</span>
        <span class="exif-k">所在目录</span><span class="exif-v" title="${esc(it.folder)}">${esc(it.folder || '—')}</span>
        <span class="exif-k">识别引擎</span><span class="exif-v">${esc(it.engine || '—')}</span>
      </div>
      <div style="display:flex;gap:6px;margin-top:10px">
        <button class="btn btn-sm" style="flex:1" onclick="openInSystem(${it.id}, true)">打开目录</button>
        <button class="btn btn-sm" style="flex:1" onclick="openLightbox(${it.id})">大图预览</button>
      </div>
    </div>`;
}

/* ==================== 悬浮批量胶囊 & 跨页提示 (Hardening #5) ==================== */
function updatePhotoDock() {
  const n = state.photoSelected.size;
  const pageIds = new Set((state.photoData.items || []).map(x => x.id));
  let hasCrossPage = false;
  for (const id of state.photoSelected) {
    if (!pageIds.has(id)) { hasCrossPage = true; break; }
  }

  const pill = document.getElementById('photoBatchPill');
  if (pill) pill.classList.toggle('visible', state.view === 'photos' && n > 0);
  const inspOpen = Boolean(n === 1 && !state.inspectorUserCollapsed);
  const qCats = document.getElementById('photoQuickCats');
  if (qCats) {
    qCats.style.display = inspOpen ? 'none' : 'flex';
    if (qCats.nextElementSibling && qCats.nextElementSibling.classList.contains('batch-sep')) {
      qCats.nextElementSibling.style.display = inspOpen ? 'none' : 'block';
    }
  }
  const infoEl = document.getElementById('photoDockInfo');
  if (infoEl) infoEl.textContent = hasCrossPage ? `已跨页全选 ${fmtNum(n)} 张` : `已选 ${fmtNum(n)} 张`;
  const crossTag = document.getElementById('photoCrossTag');
  if (crossTag) crossTag.style.display = hasCrossPage ? 'inline-flex' : 'none';

  const aiRunning = Boolean(state.tasks.ai && state.tasks.ai.running);
  const aiSelBtn = document.getElementById('photoAiSelBtn');
  if (aiSelBtn) aiSelBtn.disabled = n === 0 || aiRunning;
  const moveBtn = document.getElementById('photoMoveBtn');
  if (moveBtn) {
    moveBtn.disabled = n === 0;
    moveBtn.textContent = n ? `归位（${fmtNum(n)}）` : '搬进对应目录';
  }
}

/* ==================== 明确下拉菜单：运行识别 ▾ / 选择 ▾ / 右键菜单 ==================== */
function _openPopoverAt(menuId, anchorEl, html) {
  const menu = document.getElementById(menuId);
  if (!menu) return;
  const wasOpen = menu.classList.contains('open');
  closeAllPopovers();
  if (wasOpen) return;
  menu.innerHTML = html;
  const r = anchorEl.getBoundingClientRect();
  menu.style.top = (r.bottom + 6) + 'px';
  menu.style.left = Math.min(r.left, window.innerWidth - 235) + 'px';
  menu.classList.add('open');
}

function togglePhotoAiMenu(ev) {
  ev.stopPropagation();
  const unconfCnt = (state.photoData.counts && state.photoData.counts.unconfirmed) || 0;
  const selCnt = state.photoSelected.size;
  const aiRunning = Boolean(state.tasks.ai && state.tasks.ai.running);
  _openPopoverAt('photoAiMenu', ev.currentTarget, `
    <div class="menu-title">AI 视觉识别</div>
    <button class="menu-item" ${aiRunning ? 'disabled' : ''} onclick="closeAllPopovers();startPhotoAi('unconfirmed')">
      <span>识别所有「待确认」照片</span><span class="menu-sub">${fmtNum(unconfCnt)} 张</span>
    </button>
    <button class="menu-item" ${aiRunning || !selCnt ? 'disabled' : ''} onclick="closeAllPopovers();startPhotoAi('selected')">
      <span>重新识别当前已选照片</span><span class="menu-sub">${fmtNum(selCnt)} 张</span>
    </button>
    <button class="menu-item" onclick="closeAllPopovers();correctOldRules()">
      <span>规则校正旧错标（免模型）</span><span class="menu-sub">EXIF/分辨率</span>
    </button>
    <div class="menu-sep"></div>
    <button class="menu-item" onclick="closeAllPopovers();openDrawer('settings', 'ai')">
      <span>管理多厂商视觉模型接口…</span><span class="menu-sub">Ollama / API</span>
    </button>
  `);
}

function togglePhotoSelectMenu(ev) {
  ev.stopPropagation();
  const pageCnt = (state.photoData.items || []).length;
  const catCnt = (state.photoData.all_ids || []).length;
  _openPopoverAt('photoSelectMenu', ev.currentTarget, `
    <div class="menu-title">批量选择范围</div>
    <button class="menu-item" onclick="closeAllPopovers();selectPhotoPage()">
      <span>全选本页显示</span><span class="menu-sub">${fmtNum(pageCnt)} 张</span>
    </button>
    <button class="menu-item" onclick="closeAllPopovers();selectAllFilteredPhotos()">
      <span>全选当前分类全部（含跨页）</span><span class="menu-sub">${fmtNum(catCnt)} 张</span>
    </button>
    <button class="menu-item" onclick="closeAllPopovers();selectAllLibraryPhotos()">
      <span>切到「全部照片」并全选</span><span class="menu-sub">全图库</span>
    </button>
    <div class="menu-sep"></div>
    <button class="menu-item" onclick="closeAllPopovers();invertPhotoPage()">
      <span>反选本页</span>
    </button>
    <button class="menu-item" onclick="closeAllPopovers();clearPhotoSel()">
      <span>取消全部选择</span><span class="menu-sub">Esc</span>
    </button>
  `);
}

function openPhotoContextMenu(ev, id) {
  ev.preventDefault();
  ev.stopPropagation();
  closeAllPopovers();
  if (!state.photoSelected.has(id)) {
    state.photoSelected = new Set([id]);
    syncPhotoSelectionDOM();
  }
  const menu = document.getElementById('photoContextMenu');
  if (!menu) return;
  const cats = getEnabledPhotoCats();
  menu.innerHTML = `
    <div class="menu-title">已选 ${fmtNum(state.photoSelected.size)} 张</div>
    <button class="menu-item" onclick="closeAllPopovers();openLightbox(${id})"><span>空格速览大图</span><span class="menu-sub">Space</span></button>
    <div class="menu-sep"></div>
    <div class="menu-title">归类到</div>
    ${cats.map((c, i) => `
      <button class="menu-item" onclick="closeAllPopovers();relabelPhotos('${esc(c.key)}')">
        <span class="cat-dot" style="background:${esc(c.color || '#3B82F6')}"></span>
        <span>${esc(c.name)}</span>
        ${i < 9 ? `<span class="menu-sub">${i + 1}</span>` : ''}
      </button>`).join('')}
    <div class="menu-sep"></div>
    <button class="menu-item" onclick="closeAllPopovers();startPhotoAi('selected')"><span>AI 重新识别已选</span></button>
    <button class="menu-item" onclick="closeAllPopovers();openInSystem(${id}, true)"><span>在资源管理器中显示</span></button>
    <button class="menu-item" onclick="closeAllPopovers();openInSystem(${id}, false)"><span>用系统默认程序打开</span></button>
  `;
  menu.classList.add('open');
  const mw = menu.offsetWidth || 220;
  const mh = menu.offsetHeight || 280;
  menu.style.left = Math.max(8, Math.min(ev.clientX, window.innerWidth - mw - 8)) + 'px';
  menu.style.top = Math.max(8, Math.min(ev.clientY, window.innerHeight - mh - 8)) + 'px';
}

function selectPhotoPage() {
  const ids = (state.photoData.items || []).map(x => x.id);
  state.photoSelected = new Set(ids);
  syncPhotoSelectionDOM();
  toast(`已全选本页 ${fmtNum(ids.length)} 张`);
}

function selectAllFilteredPhotos() {
  const all = state.photoData.all_ids || [];
  state.photoSelected = new Set(all);
  syncPhotoSelectionDOM();
  toast(`已全选当前分类全部 ${fmtNum(all.length)} 张（含跨页）`);
}

async function selectAllLibraryPhotos() {
  state.photoCat = 'all';
  state.photoBatchOnly = false;
  await loadPhotos(1);
  const all = state.photoData.all_ids || [];
  state.photoSelected = new Set(all);
  syncPhotoSelectionDOM();
  toast(`已全选图库全部 ${fmtNum(all.length)} 张照片`);
}

function invertPhotoPage() {
  const next = new Set(state.photoSelected);
  (state.photoData.items || []).forEach(x => {
    if (next.has(x.id)) next.delete(x.id);
    else next.add(x.id);
  });
  state.photoSelected = next;
  syncPhotoSelectionDOM();
}

function clearPhotoSel() {
  state.photoSelected.clear();
  syncPhotoSelectionDOM();
}

function sortPhotoBy(field) {
  const sel = document.getElementById('photoSort');
  if (sel && sel.value === field) {
    state.photoOrder = state.photoOrder === 'desc' ? 'asc' : 'desc';
  } else if (sel) {
    if ([...sel.options].some(o => o.value === field)) sel.value = field;
    state.photoOrder = 'desc';
  }
  const btn = document.getElementById('photoOrderBtn');
  if (btn) btn.textContent = state.photoOrder === 'desc' ? '↓ 降序' : '↑ 升序';
  loadPhotos(1);
}

/* ==================== 分类修改 + Ctrl+Z 撤销栈 ==================== */
async function applyCluster(idx, label) {
  const c = state.photoClusters[idx];
  if (!c || !c.file_ids || !c.file_ids.length) return;
  try {
    const res = await apiPost('/api/photos/relabel', { file_ids: c.file_ids, label });
    toast(`已将 ${res.count} 张标为「${getPhotoCat(label).name}」`);
    await loadPhotos(1);
    await loadOverview();
  } catch (_e) {}
}

async function relabelPhotos(label, explicitIds = null, fromLightbox = false) {
  const fids = explicitIds ? [...explicitIds] : Array.from(state.photoSelected);
  if (!fids.length) return;
  const prevMap = fids.map(id => {
    const it = state.itemCache.get(Number(id));
    return { id: Number(id), oldLabel: (it && it.label) || 'unconfirmed' };
  });
  try {
    const res = await apiPost('/api/photos/relabel', { file_ids: fids, label });
    state.photoUndoStack.push(prevMap);
    if (state.photoUndoStack.length > 30) state.photoUndoStack.shift();

    const cat = getPhotoCat(label);
    fids.forEach(id => {
      const it = state.itemCache.get(Number(id));
      if (it) { it.label = label; it.label_name = cat.name; }
    });
    if (!explicitIds) state.photoSelected.clear();

    if (fromLightbox) {
      showHud(`<span class="cat-dot" style="background:${esc(cat.color || '#3B82F6')}"></span> 已归类 → ${esc(cat.name)}`);
    } else {
      toast(`已将 ${res.count} 张归类为「${cat.name}」`, 3400, undoPhotoRelabel);
    }

    await loadPhotos(state.photoPage);
    await loadOverview();
    const badge = document.getElementById(`sb-cnt-${label}`);
    if (badge) {
      badge.classList.add('bump');
      setTimeout(() => badge.classList.remove('bump'), 260);
    }
    if (fromLightbox && state.lightboxPhotoId != null) {
      openLightbox(state.lightboxPhotoId);
    }
  } catch (_e) {}
}

async function undoPhotoRelabel() {
  const prev = state.photoUndoStack.pop();
  if (!prev || !prev.length) {
    toast('没有可撤销的分类操作');
    return;
  }
  const byLabel = new Map();
  prev.forEach(({ id, oldLabel }) => {
    if (!byLabel.has(oldLabel)) byLabel.set(oldLabel, []);
    byLabel.get(oldLabel).push(id);
  });
  try {
    for (const [lab, ids] of byLabel.entries()) {
      await apiPost('/api/photos/relabel', { file_ids: ids, label: lab }, true);
    }
    toast(`已撤销 ${prev.length} 张照片的分类修改`);
    await loadPhotos(state.photoPage);
    await loadOverview();
    if (state.lightboxPhotoId != null) openLightbox(state.lightboxPhotoId);
  } catch (e) {
    toast('撤销失败：' + e.message);
  }
}

/* ==================== 自定义照片分类管理弹窗 ==================== */
async function openCategoryManager() {
  try {
    const data = await apiGet('/api/categories');
    syncPhotoCategories(data.categories || []);
    _renderCategoryManagerModal(data);
  } catch (e) {
    toast('读取分类列表失败：' + e.message);
  }
}

function _renderCategoryManagerModal(data) {
  const cats = data.categories || state.photoCategories || [];
  const warn = Boolean(data.warn_over_8);
  showModal(`
    <div class="modal-head">
      <div class="modal-title">自定义照片分类管理</div>
      <button class="btn btn-ghost btn-sm" onclick="closeModal()">完成</button>
    </div>
    <div class="modal-body">
      ${warn ? `<div class="warn-banner" style="margin-bottom:0">当前已启用 ${data.enabled_count} 个分类：4B 本机小模型建议控制在 8 个以内，以维持最高识别准确率。</div>` : ''}
      <div class="set-hint">内置 4 类支持改名、改目录结构与停用（保留底层缓存键，现有 29,446 项缓存 100% 兼容）；自定义分类支持随时新增或删除（删除后原属照片自动安全回退到「待确认」）。</div>
      <div style="display:flex;flex-direction:column;gap:8px">
        ${cats.map(c => `
          <div style="display:flex;align-items:center;gap:6px;padding:8px;background:var(--paper);border:1px solid var(--line);border-radius:7px;flex-wrap:wrap">
            <span class="cat-dot" style="background:${esc(c.color || '#3B82F6')};width:10px;height:10px"></span>
            <input class="set-input" style="width:105px;height:26px;font-size:12px" value="${esc(c.name)}" onchange="updateCategoryField('${esc(c.key)}', {name:this.value})">
            <input class="set-input" style="flex:1;min-width:150px;height:26px;font-size:11.5px" value="${esc(c.prompt || '')}" placeholder="给 AI 的一句识别描述" onchange="updateCategoryField('${esc(c.key)}', {prompt:this.value})">
            <select class="select-sm" style="height:26px" onchange="updateCategoryField('${esc(c.key)}', {structure:this.value})">
              <option value="year" ${c.structure === 'year' ? 'selected' : ''}>按年份</option>
              <option value="flat" ${c.structure !== 'year' ? 'selected' : ''}>平铺</option>
            </select>
            <button class="btn btn-sm" onclick="updateCategoryField('${esc(c.key)}', {enabled:${c.enabled === false ? 'true' : 'false'}})">${c.enabled === false ? '已停用' : '已启用'}</button>
            ${c.builtin
              ? `<span style="font-size:11px;color:var(--dim);width:32px;text-align:center">内置</span>`
              : `<button class="btn btn-sm btn-danger" data-cat-key="${esc(c.key)}" data-cat-name="${esc(c.name)}" onclick="deleteCustomCategoryBtn(this)">删除</button>`
            }
          </div>
        `).join('')}
      </div>
      <div style="border-top:1px solid var(--line);padding-top:12px;display:flex;gap:6px;flex-wrap:wrap">
        <input class="set-input" id="newCatNameInp" style="width:130px;height:30px" placeholder="新分类名称">
        <input class="set-input" id="newCatPromptInp" style="flex:1;min-width:160px;height:30px" placeholder="给 AI 的识别描述（如：发票、小票、快递单）">
        <select class="select-sm" id="newCatStructSel" style="height:30px">
          <option value="year">按年份分目录</option>
          <option value="flat">平铺单目录</option>
        </select>
        <button class="btn btn-primary btn-sm" style="height:30px" onclick="createCustomCategory()">+ 新增分类</button>
      </div>
    </div>
  `);
}

async function createCustomCategory() {
  const name = (document.getElementById('newCatNameInp')?.value || '').trim();
  const prompt = (document.getElementById('newCatPromptInp')?.value || '').trim();
  const structure = document.getElementById('newCatStructSel')?.value || 'year';
  if (!name) { toast('请先输入新分类名称'); return; }
  try {
    const res = await apiPost('/api/categories/add', { name, prompt, structure });
    syncPhotoCategories(res.categories || []);
    _renderCategoryManagerModal(res);
    toast(`已新增自定义分类「${name}」`);
    if (state.view === 'photos') renderPhotos();
  } catch (_e) {}
}

async function updateCategoryField(key, patchObj) {
  try {
    const res = await apiPost('/api/categories/update', { key, ...patchObj });
    syncPhotoCategories(res.categories || []);
    _renderCategoryManagerModal(res);
    toast('已更新分类配置');
    if (state.view === 'photos') loadPhotos(state.photoPage);
  } catch (_e) {
    openCategoryManager();
  }
}

function deleteCustomCategoryBtn(btn) {
  if (!btn || !btn.dataset) return;
  deleteCustomCategory(btn.dataset.catKey || '', btn.dataset.catName || '');
}

async function deleteCustomCategory(key, name) {
  try {
    const res = await apiPost('/api/categories/delete', { key });
    syncPhotoCategories(res.categories || []);
    // Hardening #7: 删除分类后清空选中态，防止残留失效 ID
    state.photoSelected.clear();
    if (state.photoCat === key) state.photoCat = 'unconfirmed';
    _renderCategoryManagerModal(res);
    toast(`已删除「${name}」，${fmtNum(res.reverted || 0)} 张原属照片已安全回退「待确认」`);
    if (state.view === 'photos') await loadPhotos(1);
    await loadOverview();
  } catch (_e) {}
}

/* ==================== AI 启动 / 规则校正 / 归位 ==================== */
async function correctOldRules() {
  try {
    await apiPost('/api/photos/correct-rules', {});
    toast('已启动规则校正（仅跑 EXIF 与屏幕分辨率，不碰手动决定）');
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

function syncQuickModelSelects(ol) {
  const cur = (ol && ol.engine) || 'qwen3.5:4b';
  const list = [];
  const seen = new Set();
  const push = (m) => { if (m && !seen.has(m)) { seen.add(m); list.push(m); } };
  push(cur);
  ((ol && ol.models) || []).forEach(push);
  const html = list.map(m => `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>模型：${esc(m)}</option>`).join('');
  ['photoModelSel', 'videoModelSel'].forEach(id => {
    const sel = document.getElementById(id);
    if (sel) { sel.innerHTML = html; sel.value = cur; }
  });
}

async function switchModelQuick(modelName) {
  if (!modelName) return;
  try {
    const res = await apiPost('/api/settings', { vision_engine: modelName, vision_enabled: true });
    state.settings = res.settings;
    await loadOverview();
    toast(`已切换模型为 ${modelName}`);
  } catch (_e) {}
}

async function startPhotoAi(scope = 'unconfirmed') {
  const isOpenAi = (state.overview && state.overview.ollama && state.overview.ollama.provider === 'openai_compat');
  if (!isOpenAi && typeof ensureOllamaOrWizard === 'function' && !(await ensureOllamaOrWizard())) return;
  const sel = document.getElementById('photoModelSel');
  const model = sel ? sel.value : '';
  const payload = { scope, model };
  if (scope === 'selected') {
    const fids = Array.from(state.photoSelected);
    if (!fids.length) { toast('请先勾选要重新识别的照片'); return; }
    payload.file_ids = fids;
  }
  try {
    const res = await apiPost('/api/photos/ai-start', payload);
    const label = scope === 'selected' ? `选中的 ${res.count || 0} 张照片` : `${res.count || 0} 张待确认照片`;
    toast(`已用 ${res.model || model || '当前模型'} 启动识别：仅跑 ${label}`);
    if (scope === 'selected') {
      state.photoSelected.clear();
      syncPhotoSelectionDOM();
    }
    state.lastAiRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function openPhotoMoveModal() {
  const fids = Array.from(state.photoSelected);
  if (!fids.length) return;
  try {
    const prev = await apiPost('/api/photos/preview', { file_ids: fids });
    const hasProb = prev.problems && prev.problems.length > 0;
    const catParts = Object.entries(prev.by_cat || {}).map(([k, v]) => `${getPhotoCat(k).name} ${v} 张`).join('、');
    const skipNote = prev.skipped_count ? `（已自动跳过 ${prev.skipped_count} 张「待确认」照片，它们会留在原地）` : '';
    const sampleText = (prev.samples || []).join('\n') + (prev.file_count > 15 ? `\n… 共 ${prev.file_count} 张` : '');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">照片分类归位预览</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div>本次将搬动 <strong>${fmtNum(prev.file_count)}</strong> 张照片（<strong>${esc(prev.bytes_text)}</strong>）${catParts ? '：' + esc(catParts) : ''}。${esc(skipNote)}</div>
        <div class="tree-box">${esc(sampleText || '所选照片均处于「待确认」状态，请先改类或用 AI 识别后再搬')}</div>
        ${hasProb
          ? `<div class="err-note">预检拦下：${esc(prev.problems.join('；'))}</div>`
          : `<div class="safe-note">安全保障：先复制再校对，完成后才移走原件，随时可从「搬动历史」撤回。</div>`}
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">可与后台 AI 识别并行，互不打断</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" ${hasProb || !prev.file_count ? 'disabled' : ''} onclick="execPhotoMove()">确认搬进对应目录</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

async function execPhotoMove() {
  const fids = Array.from(state.photoSelected);
  try {
    await apiPost('/api/photos/move', { file_ids: fids });
    state.photoSelected.clear();
    closeModal();
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

function toggleColMenu(ev) {
  ev.stopPropagation();
  const pop = document.getElementById('photoColPop');
  if (!pop) return;
  if (pop.classList.contains('open')) { pop.classList.remove('open'); return; }
  pop.innerHTML = PHOTO_COL_DEFS.map(c => `
    <label>
      <input type="checkbox" ${state.photoCols.includes(c.key) ? 'checked' : ''} onchange="togglePhotoCol('${c.key}', this.checked)">
      <span>${esc(c.label)}</span>
    </label>
  `).join('');
  pop.classList.add('open');
}

function closeColMenu() {
  const pop = document.getElementById('photoColPop');
  if (pop) pop.classList.remove('open');
}

async function togglePhotoCol(key, on) {
  if (on && !state.photoCols.includes(key)) state.photoCols.push(key);
  else if (!on) state.photoCols = state.photoCols.filter(x => x !== key);
  renderPhotos();
  try { await apiPost('/api/settings', { columns_photos: state.photoCols }, true); } catch (_e) {}
}


function toggleInlineAddCat() {
  const sb = document.getElementById('appSidebar');
  if (sb && sb.classList.contains('collapsed') && typeof toggleLeftSidebar === 'function') {
    toggleLeftSidebar();
  }
  const box = document.getElementById('addCatBox');
  const inp = document.getElementById('addCatInlineInp');
  if (!box || !inp) return;
  if (box.classList.toggle('open')) {
    inp.value = '';
    setTimeout(() => inp.focus(), 30);
  }
}

(function bindInlineAddCat() {
  const inp = document.getElementById('addCatInlineInp');
  if (!inp) return;
  inp.addEventListener('keydown', async (e) => {
    if (e.key === 'Escape') {
      document.getElementById('addCatBox')?.classList.remove('open');
      return;
    }
    if (e.key === 'Enter') {
      const name = inp.value.trim();
      if (!name) return;
      try {
        const res = await apiPost('/api/categories/add', { name, prompt: name, structure: 'year' });
        syncPhotoCategories(res.categories || []);
        document.getElementById('addCatBox')?.classList.remove('open');
        toast(`已新增分类「${name}」`);
        if (state.view === 'photos') renderPhotos();
      } catch (_e) {}
    }
  });
})();

function startInlineRenameSidebarCat(ev, key) {
  ev.stopPropagation();
  const lbl = document.getElementById(`sb-lbl-${key}`);
  const cat = getPhotoCat(key);
  if (!lbl || !cat) return;
  const inp = document.createElement('input');
  inp.className = 'inline-inp';
  inp.style.height = '22px';
  inp.value = cat.name;
  lbl.replaceWith(inp);
  inp.focus();
  inp.select();
  let committed = false;
  const commit = async () => {
    if (committed) return;
    committed = true;
    const v = inp.value.trim();
    if (v && v !== cat.name) {
      try {
        const res = await apiPost('/api/categories/update', { key, name: v });
        syncPhotoCategories(res.categories || []);
        toast(`已重命名为「${v}」`);
        if (state.view === 'photos') loadPhotos(state.photoPage);
        return;
      } catch (_e) {}
    }
    renderSidebarCategories();
  };
  inp.addEventListener('blur', commit);
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') inp.blur();
    if (e.key === 'Escape') { inp.value = cat.name; inp.blur(); }
  });
}
