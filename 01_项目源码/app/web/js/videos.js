// Livepair Studio v3 前端模块：videos.js
// ==================== 视图 5：视频 ====================
const debouncedLoadVideos = debounce(() => loadVideos(1), 260);

function setVideoCat(cat, btn) {
  state.videoCat = cat;
  document.querySelectorAll('#videoCatPills .pill').forEach(p => p.classList.remove('active'));
  if (btn) btn.classList.add('active');
  state.videoSelected.clear();
  loadVideos(1);
}

function setVideoMode(mode) {
  state.videoMode = mode;
  document.getElementById('vvGridBtn').classList.toggle('active', mode === 'grid');
  document.getElementById('vvTableBtn').classList.toggle('active', mode === 'table');
  renderVideos();
}

async function loadVideos(page = 1) {
  const reqId = ++state.videoReqSeq;
  state.videoPage = page;
  const q = (document.getElementById('videoSearch').value || '').trim();
  const sort = document.getElementById('videoSort').value || 'duration';
  try {
    const qs = new URLSearchParams({
      cat: state.videoCat, q, sort, order: 'desc', page: String(page), page_size: '60',
    });
    const data = await apiGet('/api/videos?' + qs.toString());
    if (reqId !== state.videoReqSeq) return;
    state.videoPage = data.page || 1;
    state.videoData = data;
    _pruneSet(state.videoSelected, data.all_ids);
    renderVideos();
  } catch (e) {
    if (reqId === state.videoReqSeq) toast('加载视频列表失败：' + e.message);
  }
}

function renderVideos() {
  const d = state.videoData;
  ['all', 'unlabeled', 'video_shot', 'video_screen', 'video_short', 'video_other'].forEach(k => {
    const el = document.getElementById('vc-' + k);
    if (el) el.textContent = fmtNum(d.counts[k] || 0);
  });

  const body = document.getElementById('videoBody');
  const pager = document.getElementById('videoPager');
  if (!d.items.length) {
    body.innerHTML = `<div class="empty-state"><h3>这一类没有视频</h3><p>已自动排除实况配对视频；未分析视频可点右上角「AI 抽帧分析」或手动勾选改类。</p></div>`;
    pager.innerHTML = '';
    updateVideoDock();
    return;
  }

  d.items.forEach(cacheMeta);

  if (state.videoMode === 'grid') {
    body.innerHTML = `<div class="photo-grid">` + d.items.map(it => {
      const sel = state.videoSelected.has(it.id);
      const info = VIDEO_CATS[it.label] || VIDEO_CATS.unlabeled;
      return `
        <div class="p-card ${sel ? 'selected' : ''}" onclick="clickVideoCard(${it.id}, event)">
          <div class="p-img">
            <img class="thumb-img" src="${thumbUrl(it.id)}" decoding="async" alt="">
            <div class="p-check">✓</div>
            <span class="p-cat ${info.cls}">${esc(info.name)}</span>
            <span class="p-dur">${esc(it.dur_text)}</span>
            <button class="p-zoom" onclick="event.stopPropagation();openLightbox(${it.id})">播放预览</button>
          </div>
          <div class="p-body">
            <div class="p-name" title="${esc(it.name)}">${esc(it.name)}</div>
            <div class="p-why" title="${esc(it.evidence)}">${esc(it.size_text)} · ${esc(it.evidence)}</div>
          </div>
        </div>`;
    }).join('') + `</div>`;
  } else {
    const rowsHtml = d.items.map(it => {
      const sel = state.videoSelected.has(it.id);
      const info = VIDEO_CATS[it.label] || VIDEO_CATS.unlabeled;
      return `
        <tr class="${sel ? 'selected' : ''}" onclick="clickVideoCard(${it.id}, event)">
          <td><input type="checkbox" ${sel ? 'checked' : ''} onclick="event.stopPropagation();clickVideoCard(${it.id}, event)"></td>
          <td><div class="td-thumb" onclick="event.stopPropagation();openLightbox(${it.id})"><img class="thumb-img" src="${thumbUrl(it.id)}" decoding="async" alt=""></div></td>
          <td style="font-weight:600;max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.path)}">${esc(it.name)}</td>
          <td><span class="badge badge-soft ${info.cls}">${esc(info.name)}</span></td>
          <td>${esc(it.dur_text)}</td>
          <td>${esc(it.dims)}</td>
          <td>${esc(it.size_text)}</td>
          <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.evidence)}">${esc(it.evidence)}</td>
          <td>${esc(it.folder)}</td>
        </tr>`;
    }).join('');
    body.innerHTML = `
      <div class="data-table-wrap">
        <table class="dt">
          <thead><tr><th style="width:32px"></th><th style="width:68px">预览</th><th>文件名</th><th>分类</th><th>时长</th><th>分辨率</th><th>大小</th><th>依据</th><th>目录</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>`;
  }

  renderPager('videoPager', d.page, d.page_size, d.total, p => loadVideos(p));
  updateVideoDock();
}

function clickVideoCard(id, ev) {
  const items = state.videoData.items || [];
  if (ev && ev.shiftKey && state.videoLastClickId != null) {
    const ids = items.map(x => x.id);
    const a = ids.indexOf(state.videoLastClickId);
    const b = ids.indexOf(id);
    if (a >= 0 && b >= 0) {
      const [lo, hi] = a < b ? [a, b] : [b, a];
      for (let i = lo; i <= hi; i++) state.videoSelected.add(ids[i]);
      renderVideos();
      return;
    }
  }
  if (state.videoSelected.has(id)) state.videoSelected.delete(id);
  else state.videoSelected.add(id);
  state.videoLastClickId = id;
  renderVideos();
}

function toggleAllVideos() {
  const allIds = (state.videoData.all_ids && state.videoData.all_ids.length)
    ? state.videoData.all_ids
    : (state.videoData.items || []).map(x => x.id);
  if (!allIds.length) return;
  const allOn = allIds.every(id => state.videoSelected.has(id));
  if (allOn) {
    allIds.forEach(id => state.videoSelected.delete(id));
  } else {
    allIds.forEach(id => state.videoSelected.add(id));
    if (allIds.length > (state.videoData.items || []).length) {
      toast(`已全选当前筛选的全部 ${fmtNum(allIds.length)} 个`);
    }
  }
  renderVideos();
}

function clearVideoSel() {
  state.videoSelected.clear();
  renderVideos();
}

function updateVideoDock() {
  const n = state.videoSelected.size;
  const pill = document.getElementById('videoBatchPill');
  if (pill) pill.classList.toggle('visible', state.view === 'videos' && n > 0);
  document.getElementById('videoDockInfo').textContent = `已选 ${fmtNum(n)} 个`;
  document.querySelectorAll('#videoQuickCats .batch-chip').forEach(b => b.disabled = n === 0);
  const aiRunning = Boolean(state.tasks.ai && state.tasks.ai.running);
  const vAiSelBtn = document.getElementById('videoAiSelBtn');
  if (vAiSelBtn) vAiSelBtn.disabled = n === 0 || aiRunning;
  const moveBtn = document.getElementById('videoMoveBtn');
  moveBtn.disabled = n === 0;
  moveBtn.textContent = n ? `归位到 视频\\（${n}）` : '归位到 视频\\';
  const allIds = (state.videoData.all_ids && state.videoData.all_ids.length)
    ? state.videoData.all_ids
    : (state.videoData.items || []).map(x => x.id);
  document.getElementById('videoAllBtn').textContent =
    allIds.length && allIds.every(id => state.videoSelected.has(id))
      ? '取消全选'
      : `全选当前 ${fmtNum(allIds.length)} 个`;
}

async function relabelVideos(label) {
  const fids = Array.from(state.videoSelected);
  if (!fids.length) return;
  try {
    const res = await apiPost('/api/videos/relabel', { file_ids: fids, label });
    state.videoSelected.clear();
    toast(`已将 ${res.count} 个视频改为「${VIDEO_CATS[label].name}」`);
    await loadVideos(state.videoPage);
    await loadOverview();
  } catch (_e) {}
}

async function startVideoAi(scope = 'pending') {
  const isOpenAi = state.settings && state.settings.vision_provider === 'openai_compat';
  if (!isOpenAi && typeof ensureOllamaOrWizard === 'function' && !(await ensureOllamaOrWizard())) return;
  const sel = document.getElementById('videoModelSel');
  const model = sel ? sel.value : '';
  const payload = { scope, model };
  if (scope === 'selected') {
    const fids = Array.from(state.videoSelected);
    if (!fids.length) { toast('请先勾选要重新分析的视频'); return; }
    payload.file_ids = fids;
  }
  try {
    const res = await apiPost('/api/videos/ai-start', payload);
    const label = scope === 'selected' ? `选中的 ${res.count || 0} 个视频` : `${res.count || 0} 个未分析与低置信度视频`;
    toast(`已用 ${res.model || model || '当前模型'} 启动视频分析：仅跑 ${label}`);
    if (scope === 'selected') {
      state.videoSelected.clear();
      renderVideos();
    }
    state.photoBatchOnly = false;
    state.lastAiRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function openVideoMoveModal() {
  const fids = Array.from(state.videoSelected);
  if (!fids.length) return;
  try {
    const prev = await apiPost('/api/videos/preview', { file_ids: fids });
    const hasProb = prev.problems && prev.problems.length > 0;
    const skipNote = prev.skipped_count ? `（已自动跳过 ${prev.skipped_count} 个「未分析」视频，它们会留在原地）` : '';
    const sampleText = (prev.samples || []).join('\n') + (prev.file_count > 15 ? `\n… 共 ${prev.file_count} 个视频` : '');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">视频分类归位预览</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div>将把 <strong>${fmtNum(prev.file_count)}</strong> 个视频（<strong>${esc(prev.bytes_text)}</strong>）平铺归位到 <code>视频\\分类名\\</code>，<strong>保留原文件名</strong>。${esc(skipNote)}</div>
        <div class="tree-box">${esc(sampleText || '所选视频均未分析，请先运行 AI 分析或手动选定分类')}</div>
        ${hasProb
          ? `<div class="err-note">预检拦下：${esc(prev.problems.join('；'))}</div>`
          : `<div class="safe-note">撞名自动加 _1、_2；先复制校对再移除原件，可撤回。</div>`}
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">实况配套视频已自动排除，不会被拆散</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn btn-primary" ${hasProb || !prev.file_count ? 'disabled' : ''} onclick="execVideoMove()">确认归位视频</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

async function execVideoMove() {
  const fids = Array.from(state.videoSelected);
  try {
    await apiPost('/api/videos/move', { file_ids: fids });
    state.videoSelected.clear();
    closeModal();
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

