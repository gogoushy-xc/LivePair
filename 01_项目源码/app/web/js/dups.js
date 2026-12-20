// Livepair Studio v3 前端模块：dups.js
// ==================== 视图 2：重复文件 ====================
const debouncedLoadDups = debounce(() => loadDups(1), 260);

function setDupFilter(kind, btn) {
  state.dupKind = kind;
  document.querySelectorAll('#dupKindPills .pill').forEach(p => p.classList.remove('active'));
  if (btn) btn.classList.add('active');
  state.dupSelected.clear();
  loadDups(1);
}

async function loadDups(page = 1) {
  const reqId = ++state.dupReqSeq;
  state.dupPage = page;
  const q = (document.getElementById('dupSearch').value || '').trim();
  const sort = document.getElementById('dupSort').value || 'size';
  try {
    const qs = new URLSearchParams({
      kind: state.dupKind, q, sort, page: String(page), page_size: '40',
    });
    const data = await apiGet('/api/dups?' + qs.toString());
    if (reqId !== state.dupReqSeq) return;
    state.dupPage = data.page || 1;
    state.dupData = data;
    _pruneSet(state.dupSelected, data.all_ids);
    renderDups();
  } catch (e) {
    if (reqId === state.dupReqSeq) toast('加载重复列表失败：' + e.message);
  }
}

function renderDups() {
  const d = state.dupData;
  document.getElementById('dc-all').textContent = fmtNum(d.counts.all);
  document.getElementById('dc-photo').textContent = fmtNum(d.counts.photo);
  document.getElementById('dc-video').textContent = fmtNum(d.counts.video);

  const list = document.getElementById('dupList');
  if (!d.groups.length) {
    list.innerHTML = `<div class="empty-state"><h3>这一类没有重复文件</h3><p>扫描完成后，字节完全相同的照片与视频会按组排在这里。</p></div>`;
  } else {
    if (typeof state.dupFocusIdx !== 'number' || state.dupFocusIdx >= d.groups.length) {
      state.dupFocusIdx = 0;
    }
    list.innerHTML = d.groups.map((g, gIdx) => {
      const checked = state.dupSelected.has(g.id);
      const focused = gIdx === state.dupFocusIdx;
      const cards = g.items.map(it => {
        cacheMeta(it);
        return `
          <div class="dup-item ${it.is_keeper ? 'keeper' : ''}">
            <div class="dup-thumb" onclick="openLightbox(${it.id})">
              <img class="thumb-img" src="${thumbUrl(it.id)}" decoding="async" alt="">
              ${it.kind === 'video' ? `<span class="p-dur">${esc(it.dur_text)}</span>` : ''}
            </div>
            <div class="dup-meta">
              <div class="dup-name" title="${esc(it.name)}">${esc(it.name)}</div>
              <div class="dup-path">${esc(it.path)}</div>
              <div class="dup-kv">
                <span>${esc(it.disk)}盘</span>
                <span>拍摄 ${esc(it.taken_at)}</span>
                <span>${esc(it.dims)}</span>
              </div>
              <div class="dup-actions">
                ${it.is_keeper
                  ? `<span class="badge badge-green">✓ 保留${it.reason ? ' · ' + esc(it.reason) : ''}</span>`
                  : `<span class="badge badge-red">将清理的副本</span>
                     <button class="btn btn-sm" onclick="setDupKeeper(${g.id}, ${it.id})">改留这个</button>`}
              </div>
            </div>
          </div>`;
      }).join('');
      return `
        <div class="dup-group ${checked ? 'selected' : ''} ${focused ? 'kbd-focus' : ''}" data-dup-idx="${gIdx}" onclick="onDupGroupClick(event, ${gIdx})">
          <div class="dg-head">
            <label class="dg-left">
              <input type="checkbox" ${checked ? 'checked' : ''} onchange="toggleDupGroup(${g.id})">
              <strong>${g.kind === 'video' ? '视频' : '照片'} · ${g.items.length} 份完全相同</strong>
            </label>
            <span class="badge badge-warm">可释放 ${esc(g.reclaim_text)}</span>
          </div>
          <div class="dg-body">${cards}</div>
        </div>`;
    }).join('');
  }

  renderPager('dupPager', d.page, d.page_size, d.total, p => loadDups(p));
  updateDupDock();
}

function toggleDupGroup(gid) {
  if (state.dupSelected.has(gid)) state.dupSelected.delete(gid);
  else state.dupSelected.add(gid);
  renderDups();
}

function toggleAllDups() {
  const ids = state.dupData.all_ids || [];
  if (!ids.length) return;
  const allOn = ids.every(id => state.dupSelected.has(id));
  if (allOn) ids.forEach(id => state.dupSelected.delete(id));
  else ids.forEach(id => state.dupSelected.add(id));
  renderDups();
}

function clearDupSel() {
  state.dupSelected.clear();
  renderDups();
}

function onDupGroupClick(ev, idx) {
  if (ev && ev.target && ev.target.closest('button,input,label,.dup-thumb')) return;
  setDupFocus(idx);
}

function setDupFocus(idx) {
  const groups = (state.dupData && state.dupData.groups) || [];
  if (!groups.length) return;
  state.dupFocusIdx = Math.max(0, Math.min(idx, groups.length - 1));
  document.querySelectorAll('#dupList .dup-group').forEach((el, i) => {
    el.classList.toggle('kbd-focus', i === state.dupFocusIdx);
  });
  const target = document.querySelector(`#dupList .dup-group[data-dup-idx="${state.dupFocusIdx}"]`);
  if (target) target.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

function cycleFocusedDupKeeper() {
  const groups = (state.dupData && state.dupData.groups) || [];
  const g = groups[state.dupFocusIdx || 0];
  if (!g || !g.items || g.items.length < 2) return;
  const curIdx = g.items.findIndex(x => x.is_keeper);
  const next = g.items[(curIdx + 1) % g.items.length];
  if (next) setDupKeeper(g.id, next.id);
}

function updateDupDock() {
  const n = state.dupSelected.size;
  const act = state.dupData.dup_action || 'recycle';
  const actLabel = act === 'delete' ? '永久删除副本' : (act === 'stage' ? '移入暂存目录' : '移入回收站');
  const pill = document.getElementById('dupBatchPill');
  if (pill) pill.classList.toggle('visible', state.view === 'dups' && n > 0);
  document.getElementById('dupDockInfo').textContent = `已选 ${fmtNum(n)} 组`;
  const btn = document.getElementById('dupExecBtn');
  btn.disabled = n === 0;
  btn.textContent = n ? `${actLabel}（${n} 组）` : actLabel;
  btn.className = act === 'delete' ? 'batch-chip danger' : 'batch-chip danger-soft';
  const ids = state.dupData.all_ids || [];
  document.getElementById('dupAllBtn').textContent =
    ids.length && ids.every(id => state.dupSelected.has(id)) ? '取消全选' : `全选当前 ${fmtNum(ids.length)} 组`;
}

async function setDupKeeper(gid, fid) {
  try {
    await apiPost('/api/dups/keeper', { group_id: gid, file_id: fid });
    toast('已切换该组保留文件');
    await loadDups(state.dupPage);
  } catch (_e) {}
}

async function openDupConfirm() {
  const gids = Array.from(state.dupSelected);
  if (!gids.length) return;
  try {
    const prev = await apiPost('/api/dups/preview', { group_ids: gids });
    const act = prev.action || 'recycle';
    const isDel = act === 'delete';
    const actTitle = isDel ? '永久删除重复副本（不可恢复）' : (act === 'stage' ? '将重复副本移入暂存目录' : '将重复副本移入 Windows 回收站');
    const safeHtml = isDel
      ? `<div class="err-note">高危操作：永久删除不会经过回收站，无法撤回。请在下方输入「删除」二字解锁执行按钮。</div>
         <input class="set-input" id="dupConfirmWord" placeholder="请输入：删除" oninput="checkDupDelWord()">`
      : `<div class="safe-note">${act === 'stage' ? '安全保障：副本会移入暂存目录，可在「搬动历史」里一键撤回。' : '安全保障：每组均保留 1 份，其余移入系统回收站，随时可从回收站找回。'}</div>`;
    const sampleText = (prev.samples || []).join('\n') + (prev.file_count > 12 ? `\n… 另有 ${prev.file_count - 12} 个文件` : '');
    showModal(`
      <div class="modal-head">
        <div class="modal-title">${actTitle}</div>
        <button class="btn btn-ghost btn-sm" onclick="closeModal()">关闭</button>
      </div>
      <div class="modal-body">
        <div>共选中 <strong>${fmtNum(prev.group_count)}</strong> 组，将清理 <strong>${fmtNum(prev.file_count)}</strong> 个重复副本，释放 <strong>${esc(prev.bytes_text)}</strong>。</div>
        <div class="tree-box">${esc(sampleText || '无可清理副本')}</div>
        ${safeHtml}
      </div>
      <div class="modal-foot">
        <span style="font-size:12px;color:var(--dim)">只清理未被标为「保留」的副本</span>
        <div style="display:flex;gap:8px">
          <button class="btn" onclick="closeModal()">取消</button>
          <button class="btn ${isDel ? 'btn-danger' : 'btn-warm'}" id="dupModalRunBtn" ${isDel ? 'disabled' : ''} onclick="execDupCleanup()">确认执行</button>
        </div>
      </div>
    `);
  } catch (_e) {}
}

function checkDupDelWord() {
  const inp = document.getElementById('dupConfirmWord');
  const btn = document.getElementById('dupModalRunBtn');
  if (inp && btn) btn.disabled = inp.value.trim() !== '删除';
}

async function execDupCleanup() {
  const gids = Array.from(state.dupSelected);
  const wordInp = document.getElementById('dupConfirmWord');
  const confirmWord = wordInp ? wordInp.value.trim() : '';
  try {
    await apiPost('/api/dups/exec', { group_ids: gids, confirm_word: confirmWord });
    state.dupSelected.clear();
    closeModal();
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

