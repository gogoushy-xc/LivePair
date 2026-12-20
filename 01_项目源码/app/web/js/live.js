// Livepair Studio v3 前端模块：live.js
// ==================== 视图 3：动态照片 ====================
const debouncedLoadLive = debounce(() => loadLive(1), 260);

function _isConflictGroupMode() {
  const d = state.liveData || {};
  return state.liveTier === 'conflict' && !state.liveDarkroom && Array.isArray(d.conflict_groups) && d.conflict_groups.length > 0;
}

function _syncConflictGroupState(groups) {
  const validKeys = new Set();
  for (const g of (groups || [])) {
    validKeys.add(g.group_key);
    const pIds = new Set((g.photos || []).map(x => x.id));
    const vIds = new Set((g.videos || []).map(x => x.id));
    const cur = state.liveConflictSel.get(g.group_key);
    const pid = (cur && pIds.has(cur.photo_id)) ? cur.photo_id : g.default_photo_id;
    const vid = (cur && vIds.has(cur.video_id)) ? cur.video_id : g.default_video_id;
    state.liveConflictSel.set(g.group_key, { photo_id: pid, video_id: vid });
  }
  for (const k of Array.from(state.liveConflictSel.keys())) {
    if (!validKeys.has(k)) state.liveConflictSel.delete(k);
  }
  _pruneSet(state.liveConflictChecked, Array.from(validKeys));
}

function setLiveTier(tier, btn) {
  state.liveTier = tier;
  document.querySelectorAll('#liveTierPills .pill').forEach(p => p.classList.remove('active'));
  if (btn) btn.classList.add('active');
  state.liveSelected.clear();
  state.liveConflictChecked.clear();
  loadLive(1);
}

async function loadLive(page = 1) {
  const reqId = ++state.liveReqSeq;
  state.livePage = page;
  const q = (document.getElementById('liveSearch').value || '').trim();
  try {
    const qs = new URLSearchParams({
      tier: state.liveTier, q, page: String(page), page_size: '50',
    });
    const data = await apiGet('/api/live?' + qs.toString());
    if (reqId !== state.liveReqSeq) return;
    state.livePage = data.page || 1;
    state.liveData = data;
    _pruneSet(state.liveSelected, data.all_ids);
    if (state.liveTier === 'conflict') {
      _syncConflictGroupState(data.conflict_groups || []);
    }
    renderLive();
  } catch (e) {
    if (reqId === state.liveReqSeq) toast('加载实况列表失败：' + e.message);
  }
}

function renderConflictGroups(container, groups) {
  container.innerHTML = groups.map((g, idx) => {
    const sel = state.liveConflictSel.get(g.group_key) || {
      photo_id: g.default_photo_id,
      video_id: g.default_video_id,
    };
    const checked = state.liveConflictChecked.has(g.group_key);
    const chosenP = (g.photos || []).find(x => x.id === sel.photo_id) || g.photos[0];
    const chosenV = (g.videos || []).find(x => x.id === sel.video_id) || g.videos[0];
    const pairKey = `${chosenP.id}-${chosenV.id}`;
    const isCrossNew = !(g.existing_pairs && g.existing_pairs[pairKey]);
    const previewDst = (g.preview_dst_by_photo && g.preview_dst_by_photo[String(chosenP.id)]) || '';

    const renderOpt = (f, kind) => {
      cacheMeta(f);
      const isPicked = kind === 'photo' ? (f.id === chosenP.id) : (f.id === chosenV.id);
      const isBest = f.quality_level === 'best';
      const isWarn = f.quality_level === 'warn';
      const cls = ['cg-opt', isPicked ? 'picked' : '', isBest ? 'rec' : '', isWarn ? 'warn' : ''].filter(Boolean).join(' ');
      let badgeHtml = '';
      if (f.quality_badge) {
        if (isBest) badgeHtml = `<span class="cg-badge-best">★ ${esc(f.quality_badge)}</span>`;
        else if (isWarn) badgeHtml = `<span class="cg-badge-warn">⚠ ${esc(f.quality_badge)}</span>`;
        else badgeHtml = `<span class="badge badge-soft">${esc(f.quality_badge)}</span>`;
      }
      const clickFn = kind === 'photo'
        ? `pickConflictPhoto('${esc(g.group_key)}', ${f.id})`
        : `pickConflictVideo('${esc(g.group_key)}', ${f.id})`;
      const specExtra = kind === 'video' && f.dur_text && f.dur_text !== '—' ? ` · ${f.dur_text}` : '';
      return `
        <div class="${cls}" onclick="${clickFn}">
          <span class="cg-radio ${isPicked ? 'on' : ''}"></span>
          <div class="cg-thumb" onclick="event.stopPropagation();openLightbox(${f.id})" title="点击放大预览原件">
            <img class="thumb-img" src="${thumbUrl(f.id)}" decoding="async" alt="">
            <span class="p-tag">${kind === 'photo' ? '照片' : ('视频 ' + esc(f.dur_text || ''))}</span>
          </div>
          <div class="cg-meta">
            <div class="cg-top-row">
              ${badgeHtml}
              <span class="cg-specs">${esc(f.dims || '—')} · ${esc(f.size_text || '—')}${esc(specExtra)}</span>
            </div>
            <div class="cg-name" title="${esc(f.path)}">${esc(f.name)}</div>
            <div class="cg-sub">${esc(f.taken_at || '—')} · ${esc(f.folder || '')}</div>
          </div>
        </div>`;
    };

    const gKeyEsc = esc(g.group_key);
    return `
      <div class="cg-card ${checked ? 'selected' : ''}">
        <div class="cg-head">
          <div class="cg-head-left" onclick="toggleConflictGroupCheck('${gKeyEsc}')">
            <input type="checkbox" ${checked ? 'checked' : ''} onclick="event.stopPropagation();toggleConflictGroupCheck('${gKeyEsc}')">
            <strong>冲突大组 #${idx + 1}</strong>
            ${g.apple_id ? `<span class="badge badge-soft">编号 ${esc(g.apple_id)}</span>` : ''}
            ${g.can_cross ? `<span class="badge badge-blue">支持自由交叉匹配</span>` : ''}
            <span class="cg-reason">${esc(g.reason)}</span>
          </div>
          <div class="cg-head-actions">
            <button class="btn btn-sm btn-ghost" onclick="splitConflictGroup('${gKeyEsc}')" title="把本大组所有照片和视频都拆开释放回分类页">拆开整组</button>
            <button class="btn btn-sm btn-primary" onclick="openLiveCrossMoveModal(['${gKeyEsc}'])">按所选搬进实况目录</button>
          </div>
        </div>
        <div class="cg-split">
          <div class="cg-col">
            <div class="cg-col-title">候选照片（${g.photos.length} 张 · 点选 1 张）</div>
            <div class="cg-opt-list">${g.photos.map(f => renderOpt(f, 'photo')).join('')}</div>
          </div>
          <div class="cg-col">
            <div class="cg-col-title">候选视频（${g.videos.length} 个 · 点选 1 个）</div>
            <div class="cg-opt-list">${g.videos.map(f => renderOpt(f, 'video')).join('')}</div>
          </div>
        </div>
        <div class="cg-foot">
          <div class="cg-combo">
            <span class="cg-combo-label">当前组合：</span>
            <strong>${esc(chosenP.name)}</strong>
            <span class="cg-combo-dim">(${esc(chosenP.dims)} · ${esc(chosenP.size_text)})</span>
            <span class="pair-link">⇄</span>
            <strong>${esc(chosenV.name)}</strong>
            <span class="cg-combo-dim">(${esc(chosenV.dims)} · ${esc(chosenV.size_text)})</span>
            ${isCrossNew ? `<span class="badge badge-blue">交叉新配对</span>` : ''}
          </div>
          <div class="cg-dst">预计归位：${esc(previewDst)}（其余未选候选将安全释放回分类页，保留原文件）</div>
        </div>
      </div>`;
  }).join('');
}

function pickConflictPhoto(groupKey, photoId) {
  const cur = state.liveConflictSel.get(groupKey) || {};
  state.liveConflictSel.set(groupKey, { photo_id: photoId, video_id: cur.video_id });
  renderLive();
}

function pickConflictVideo(groupKey, videoId) {
  const cur = state.liveConflictSel.get(groupKey) || {};
  state.liveConflictSel.set(groupKey, { photo_id: cur.photo_id, video_id: videoId });
  renderLive();
}

function toggleConflictGroupCheck(groupKey) {
  if (state.liveConflictChecked.has(groupKey)) state.liveConflictChecked.delete(groupKey);
  else state.liveConflictChecked.add(groupKey);
  renderLive();
}

async function splitConflictGroup(groupKey) {
  const groups = (state.liveData && state.liveData.conflict_groups) || [];
  const g = groups.find(x => x.group_key === groupKey);
  if (!g || !g.pair_ids.length) return;
  try {
    const res = await apiPost('/api/live/split', { pair_ids: g.pair_ids });
    state.liveConflictChecked.delete(groupKey);
    toast(`已拆开该大组（${res.count} 条候选），照片和视频已安全释放回分类页`);
    await loadLive(state.livePage);
    await loadOverview();
  } catch (_e) {}
}

function renderLive() {
  const d = state.liveData;
  document.getElementById('lc-certain').textContent = fmtNum(d.counts.certain);
  document.getElementById('lc-strong').textContent = fmtNum(d.counts.strong);
  document.getElementById('lc-possible').textContent = fmtNum(d.counts.possible);
  document.getElementById('lc-conflict').textContent = fmtNum(d.counts.conflict);

  const warn = document.getElementById('liveWarn');
  const msgs = {
    certain: d.folded ? `本档含苹果实况编号一致与安卓单文件动图（已自动折叠 ${d.folded} 组重复副本）。可直接全选搬入实况目录。` : '',
    strong: '证据充分档：同目录同名且时间吻合，建议快速扫一眼缩略图，无误后成对搬进实况目录。',
    possible: '可能是一对：证据偏弱，请对照左右缩略图核对；确认不是一对点「拆开」，照片和视频会自动释放回照片/视频页。',
    conflict: '冲突大组模式：已自动归并同编号/同文件候选并高亮标注「★ 推荐 · 最高清」，左栏选照片、右栏选视频支持跨小组自由交叉匹配；未选中的低清版本会自动释放回照片/视频页，保留原文件。',
  };
  if (msgs[state.liveTier]) {
    warn.style.display = 'block';
    warn.textContent = msgs[state.liveTier];
  } else {
    warn.style.display = 'none';
  }

  const drBtn = document.getElementById('liveDarkroomBtn');
  if (drBtn) {
    drBtn.innerHTML = state.liveDarkroom
      ? '<svg class="ico" style="width:13px;height:13px" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" y1="10" x2="21" y2="10"/><line x1="3" y1="15" x2="21" y2="15"/></svg><span>返回列表</span>'
      : '<svg class="ico" style="width:13px;height:13px" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="12" y1="4" x2="12" y2="20"/></svg><span>双栏快审</span>';
    drBtn.classList.toggle('active', state.liveDarkroom);
  }

  const list = document.getElementById('liveList');
  if (_isConflictGroupMode()) {
    renderConflictGroups(list, d.conflict_groups);
  } else if (!d.items.length) {
    list.innerHTML = `<div class="empty-state"><h3>当前档位没有待处理实况</h3><p>可以切换其他置信档位查看，或点右上角「重新配对」。</p></div>`;
  } else if (state.liveDarkroom) {
    renderLiveDarkroom(list, d.items);
  } else {
    list.innerHTML = d.items.map(it => {
      cacheMeta(it.photo);
      if (it.video) cacheMeta(it.video);
      const sel = state.liveSelected.has(it.id);
      const evHtml = (it.evidence || []).map(e =>
        `<span class="${e.ok ? 'ev-ok' : 'ev-no'}">${e.ok ? '✓' : '×'} ${esc(e.k)}</span>`
      ).join('');
      const rightThumb = it.video
        ? `<div class="p-box" onclick="event.stopPropagation();openLightbox(${it.video.id})">
             <img class="thumb-img" src="${thumbUrl(it.video.id)}" decoding="async" alt="">
             <span class="p-tag">视频 ${esc(it.video.dur_text)}</span>
           </div>`
        : `<div class="p-box" onclick="event.stopPropagation();openLightbox(${it.photo.id})">
             <img class="thumb-img" src="${thumbUrl(it.photo.id, 'motion')}" decoding="async" alt="">
             <span class="p-tag">内嵌视频</span>
           </div>`;
      return `
        <div class="live-row ${sel ? 'selected' : ''}" onclick="toggleLiveItem(${it.id})">
          <input type="checkbox" ${sel ? 'checked' : ''} onclick="event.stopPropagation();toggleLiveItem(${it.id})">
          <div class="pair-thumbs">
            <div class="p-box" onclick="event.stopPropagation();openLightbox(${it.photo.id})">
              <img class="thumb-img" src="${thumbUrl(it.photo.id)}" decoding="async" alt="">
              <span class="p-tag">照片</span>
            </div>
            <span class="pair-link">⇄</span>
            ${rightThumb}
          </div>
          <div class="live-info">
            <div class="live-names">
              <span>${esc(it.photo.name)}</span>
              ${it.video ? `<span style="color:var(--dim)">+ ${esc(it.video.name)}</span>` : `<span class="badge badge-blue">安卓单文件动图</span>`}
              <span class="badge badge-soft">${it.score} 分</span>
              ${it.decision === 'confirmed' ? `<span class="badge badge-green">已确认</span>` : ''}
            </div>
            <div style="font-size:11px;color:var(--dim);display:flex;gap:12px;flex-wrap:wrap;margin:2px 0">
              <span>照片：${esc(it.photo.dims || '—')} · ${esc(it.photo.size_text || '—')}</span>
              ${it.video ? `<span>视频：${esc(it.video.dims || '—')} · ${esc(it.video.size_text || '—')}</span>` : ''}
            </div>
            <div class="ev-chips">${evHtml}</div>
            <div style="font-size:11px;color:var(--dim)">预计归位：${esc(it.preview_dst)}</div>
          </div>
        </div>`;
    }).join('');
  }

  if (_isConflictGroupMode()) {
    document.getElementById('livePager').innerHTML = '';
  } else {
    renderPager('livePager', d.page, d.page_size, d.total, p => loadLive(p));
  }
  updateLiveDock();
}

function toggleLiveItem(id) {
  if (state.liveSelected.has(id)) state.liveSelected.delete(id);
  else state.liveSelected.add(id);
  renderLive();
}

function toggleAllLive() {
  if (_isConflictGroupMode()) {
    const keys = (state.liveData.conflict_groups || []).map(g => g.group_key);
    if (!keys.length) return;
    const allOn = keys.every(k => state.liveConflictChecked.has(k));
    if (allOn) keys.forEach(k => state.liveConflictChecked.delete(k));
    else keys.forEach(k => state.liveConflictChecked.add(k));
    renderLive();
    return;
  }
  const ids = state.liveData.all_ids || [];
  if (!ids.length) return;
  const allOn = ids.every(id => state.liveSelected.has(id));
  if (allOn) ids.forEach(id => state.liveSelected.delete(id));
  else ids.forEach(id => state.liveSelected.add(id));
  renderLive();
}

function toggleLiveDarkroom() {
  state.liveDarkroom = !state.liveDarkroom;
  state.liveDarkroomIdx = 0;
  renderLive();
}

function setLiveDarkroomIdx(idx) {
  const items = (state.liveData && state.liveData.items) || [];
  if (!items.length) return;
  state.liveDarkroomIdx = ((idx % items.length) + items.length) % items.length;
  renderLive();
}

function renderLiveDarkroom(container, items) {
  if (state.liveDarkroomIdx >= items.length) state.liveDarkroomIdx = 0;
  const it = items[state.liveDarkroomIdx];
  cacheMeta(it.photo);
  if (it.video) cacheMeta(it.video);

  const evHtml = (it.evidence || []).map(e =>
    `<span class="${e.ok ? 'ev-ok' : 'ev-no'}">${e.ok ? '✓' : '×'} ${esc(e.k)}</span>`
  ).join('');

  const rightMedia = it.video
    ? `<video src="${mediaUrl(it.video.id)}" poster="${thumbUrl(it.video.id)}" controls loop autoplay muted playsinline></video>
       <span class="darkroom-tag video">实况视频 · ${esc(it.video.dur_text || '')}</span>`
    : `<img src="${thumbUrl(it.photo.id, 'motion')}" alt="">
       <span class="darkroom-tag video">安卓单文件内嵌视频</span>`;

  const rightName = it.video ? it.video.name : '内嵌在照片文件末尾';
  const rightTime = it.video ? (it.video.taken_at || '无时间') : (it.photo.taken_at || '');

  const filmHtml = items.map((x, idx) => `
    <button class="film-item ${idx === state.liveDarkroomIdx ? 'active' : ''}" onclick="setLiveDarkroomIdx(${idx})" title="${esc(x.photo.name)}">
      <img src="${thumbUrl(x.photo.id)}" decoding="async" alt="">
    </button>
  `).join('');

  container.innerHTML = `
    <div class="darkroom-stage">
      <div class="darkroom-head">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="darkroom-pill">双栏快审 · ${state.liveDarkroomIdx + 1} / ${items.length}</span>
          <span style="font-size:12px;color:var(--muted)">${it.score} 分 · 预计归位：${esc(it.preview_dst || '')}</span>
        </div>
        <div class="darkroom-kbd">
          <span><kbd>←</kbd> <kbd>→</kbd> 切换</span>
          <span><kbd>Enter</kbd> 搬进实况</span>
          <span><kbd>S</kbd> 跳过</span>
          <span><kbd>Backspace</kbd> 拆开</span>
        </div>
      </div>
      <div class="darkroom-grid">
        <div class="darkroom-pane">
          <div class="darkroom-media" onclick="openLightbox(${it.photo.id})" style="cursor:zoom-in">
            <img src="${mediaUrl(it.photo.id)}" onerror="this.onerror=null;this.src='${thumbUrl(it.photo.id)}'" alt="">
            <span class="darkroom-tag">静态照片</span>
          </div>
          <div class="darkroom-cap">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.photo.name)}</span>
            <span class="sub">${esc(it.photo.dims || '—')} · ${esc(it.photo.size_text || '—')} · ${esc(it.photo.taken_at || '无时间')}</span>
          </div>
        </div>
        <div class="darkroom-pane">
          <div class="darkroom-media">
            ${rightMedia}
          </div>
          <div class="darkroom-cap">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(rightName)}</span>
            <span class="sub">${it.video ? `${esc(it.video.dims || '—')} · ${esc(it.video.size_text || '—')} · ` : ''}${esc(rightTime)}</span>
          </div>
        </div>
      </div>
      <div class="darkroom-foot">
        <div class="darkroom-ev">${evHtml}</div>
        <div class="darkroom-actions">
          <button class="darkroom-btn" onclick="setLiveDarkroomIdx(${state.liveDarkroomIdx - 1})">上一组</button>
          <button class="darkroom-btn" onclick="darkroomSkipCurrent(${it.id})">跳过</button>
          <button class="darkroom-btn" onclick="darkroomSplitCurrent(${it.id})">不是一对（拆开）</button>
          <button class="darkroom-btn primary" onclick="darkroomMoveCurrent(${it.id})">确认并搬进实况目录</button>
        </div>
      </div>
    </div>
    <div class="darkroom-filmstrip">${filmHtml}</div>
  `;
}

async function darkroomSplitCurrent(pairId) {
  try {
    await apiPost('/api/live/split', { pair_ids: [pairId] });
    toast('已拆开该组配对');
    await loadLive(state.livePage);
    await loadOverview();
  } catch (_e) {}
}

async function darkroomSkipCurrent(pairId) {
  try {
    await apiPost('/api/live/skip', { pair_ids: [pairId] });
    toast('已跳过该组配对');
    await loadLive(state.livePage);
    await loadOverview();
  } catch (_e) {}
}

function darkroomMoveCurrent(pairId) {
  // 暗房单项归位使用独立参数，不破坏用户列表多选状态
  openLiveMoveModal([pairId]);
}

function clearLiveSel() {
  if (_isConflictGroupMode()) {
    state.liveConflictChecked.clear();
  } else {
    state.liveSelected.clear();
  }
  renderLive();
}

function updateLiveDock() {
  const pill = document.getElementById('liveBatchPill');
  if (_isConflictGroupMode()) {
    const groups = state.liveData.conflict_groups || [];
    const n = state.liveConflictChecked.size;
    if (pill) pill.classList.toggle('visible', state.view === 'live' && !state.liveDarkroom && n > 0);
    document.getElementById('liveDockInfo').textContent = `已选 ${fmtNum(n)} 个冲突大组`;
    document.getElementById('liveSplitBtn').disabled = n === 0;
    document.getElementById('liveSkipBtn').disabled = n === 0;
    const moveBtn = document.getElementById('liveMoveBtn');
    moveBtn.disabled = n === 0;
    moveBtn.textContent = n ? `按所选搬进实况（${n} 组）` : '搬进实况目录';
    const keys = groups.map(g => g.group_key);
    document.getElementById('liveAllBtn').textContent =
      keys.length && keys.every(k => state.liveConflictChecked.has(k)) ? '取消全选' : `全选当前 ${fmtNum(keys.length)} 个大组`;
    return;
  }
  const n = state.liveSelected.size;
  if (pill) pill.classList.toggle('visible', state.view === 'live' && !state.liveDarkroom && n > 0);
  document.getElementById('liveDockInfo').textContent = `已选 ${fmtNum(n)} 组`;
  document.getElementById('liveSplitBtn').disabled = n === 0;
  document.getElementById('liveSkipBtn').disabled = n === 0;
  const moveBtn = document.getElementById('liveMoveBtn');
  moveBtn.disabled = n === 0;
  moveBtn.textContent = n ? `搬进实况目录（${n} 组）` : '搬进实况目录';
  const ids = state.liveData.all_ids || [];
  document.getElementById('liveAllBtn').textContent =
    ids.length && ids.every(id => state.liveSelected.has(id)) ? '取消全选' : `全选当前 ${fmtNum(ids.length)} 组`;
}

function _selectedConflictPairIds() {
  const groups = (state.liveData && state.liveData.conflict_groups) || [];
  const pids = [];
  for (const g of groups) {
    if (state.liveConflictChecked.has(g.group_key)) {
      pids.push(...(g.pair_ids || []));
    }
  }
  return pids;
}

async function splitSelectedLive() {
  const pids = _isConflictGroupMode() ? _selectedConflictPairIds() : Array.from(state.liveSelected);
  if (!pids.length) return;
  try {
    const res = await apiPost('/api/live/split', { pair_ids: pids });
    state.liveSelected.clear();
    state.liveConflictChecked.clear();
    toast(`已拆开 ${res.count} 组，照片和视频已分别释放回照片/视频页`);
    await loadLive(state.livePage);
    await loadOverview();
  } catch (_e) {}
}

async function skipSelectedLive() {
  const pids = _isConflictGroupMode() ? _selectedConflictPairIds() : Array.from(state.liveSelected);
  if (!pids.length) return;
  try {
    const res = await apiPost('/api/live/skip', { pair_ids: pids });
    state.liveSelected.clear();
    state.liveConflictChecked.clear();
    toast(`已跳过 ${res.count} 组`);
    await loadLive(state.livePage);
    await loadOverview();
  } catch (_e) {}
}

async function openLiveCrossMoveModal(overrideKeys = null) {
  const groups = (state.liveData && state.liveData.conflict_groups) || [];
  const targetKeys = Array.isArray(overrideKeys) ? overrideKeys : Array.from(state.liveConflictChecked);
  const selections = [];
  for (const k of targetKeys) {
    const g = groups.find(x => x.group_key === k);
    if (!g) continue;
    const sel = state.liveConflictSel.get(k) || { photo_id: g.default_photo_id, video_id: g.default_video_id };
    selections.push({
      group_key: k,
      photo_id: sel.photo_id,
      video_id: sel.video_id,
      group_pair_ids: g.pair_ids || [],
    });
  }
  if (!selections.length) return;
  state.pendingLiveCrossSels = selections;
  state.pendingLiveCrossClearChecked = !Array.isArray(overrideKeys);
  try {
    const prev = await apiPost('/api/live/cross-preview', { selections });
    const hasProb = prev.problems && prev.problems.length > 0;
    const sampleText = (prev.samples || []).join('\n') + (prev.file_count > 15 ? `\n… 共 ${prev.file_count} 个文件` : '');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">实况交叉配对归位预览</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div>将按你选定的照片 × 视频组合，把 <strong>${fmtNum(selections.length)}</strong> 组实况（共 <strong>${fmtNum(prev.file_count)}</strong> 个文件，<strong>${esc(prev.bytes_text)}</strong>）成对搬进目标目录：</div>
        <div class="tree-box">${esc(sampleText || '无文件可搬')}</div>
        ${hasProb
          ? `<div class="err-note">预检拦下：${esc(prev.problems.join('；'))}</div>`
          : `<div class="safe-note">安全保障：大组内其余未选中的候选版本将自动释放回照片/视频分类页（保留原文件）；归位后可在左下角「搬动历史」随时按单组撤回重选。</div>`}
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">搬动完成后可在「搬动历史」展开单组撤回</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" ${hasProb || !prev.file_count ? 'disabled' : ''} onclick="execLiveCrossMove()">确认搬进实况目录</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

async function execLiveCrossMove() {
  const selections = Array.isArray(state.pendingLiveCrossSels) ? state.pendingLiveCrossSels : [];
  if (!selections.length) return;
  try {
    await apiPost('/api/live/cross-move', { selections });
    if (state.pendingLiveCrossClearChecked) {
      state.liveConflictChecked.clear();
    } else {
      selections.forEach(s => state.liveConflictChecked.delete(s.group_key));
    }
    state.pendingLiveCrossSels = null;
    closeModal();
    pollTasks();
  } catch (_e) {}
}

async function openLiveMoveModal(overridePids = null) {
  if (!Array.isArray(overridePids) && _isConflictGroupMode()) {
    return openLiveCrossMoveModal();
  }
  const pids = Array.isArray(overridePids) ? overridePids.slice() : Array.from(state.liveSelected);
  if (!pids.length) return;
  state.pendingLiveMovePids = pids;
  state.pendingLiveMoveClearSel = !Array.isArray(overridePids);
  try {
    const prev = await apiPost('/api/live/preview', { pair_ids: pids });
    const hasProb = prev.problems && prev.problems.length > 0;
    const sampleText = (prev.samples || []).join('\n') + (prev.file_count > 15 ? `\n… 共 ${prev.file_count} 个文件` : '');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">实况成对归位预览</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div>将把选中的 <strong>${fmtNum(pids.length)}</strong> 组实况（共 <strong>${fmtNum(prev.file_count)}</strong> 个文件，<strong>${esc(prev.bytes_text)}</strong>）成对搬进目标目录：</div>
        <div class="tree-box">${esc(sampleText || '无文件可搬')}</div>
        ${hasProb
          ? `<div class="err-note">预检拦下：${esc(prev.problems.join('；'))}</div>`
          : `<div class="safe-note">安全保障：先复制并校对大小，再删原件；实况照片和视频同组事务，撤回时一并还原。</div>`}
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">搬动完成后可在左下角「搬动历史」按批或单组撤回</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" ${hasProb || !prev.file_count ? 'disabled' : ''} onclick="execLiveMove()">确认搬进实况目录</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

async function execLiveMove() {
  const pids = Array.isArray(state.pendingLiveMovePids) && state.pendingLiveMovePids.length
    ? state.pendingLiveMovePids.slice()
    : Array.from(state.liveSelected);
  if (!pids.length) return;
  try {
    await apiPost('/api/live/move', { pair_ids: pids });
    if (state.pendingLiveMoveClearSel !== false) {
      state.liveSelected.clear();
    } else {
      pids.forEach(id => state.liveSelected.delete(id));
    }
    state.pendingLiveMovePids = null;
    closeModal();
    pollTasks();
  } catch (_e) {}
}

