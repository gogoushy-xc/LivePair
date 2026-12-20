// Livepair v4 Eagle Craft 前端模块：overview.js
// ==================== 视图 1：总览 ====================
async function loadOverview() {
  try {
    const ov = await apiGet('/api/overview');
    state.overview = ov;
    if (ov && ov.cache_epoch) state.cacheEpoch = String(ov.cache_epoch);
    if (ov && Array.isArray(ov.photo_categories)) syncPhotoCategories(ov.photo_categories);
    renderOverview(ov);
  } catch (e) {
    toast('加载总览失败：' + e.message);
  }
}

function renderOverview(ov) {
  const verEl = document.getElementById('appVer');
  if (verEl) verEl.textContent = 'v' + (ov.app_version || '4.0');

  // 侧栏徽章
  const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
  setTxt('nb-dups', fmtNum(ov.modules.dups.groups));
  setTxt('nb-live', fmtNum(ov.modules.live.pending + ov.modules.live.confirmed));
  setTxt('nb-photos', fmtNum(ov.modules.photos.wait));
  setTxt('nb-videos', fmtNum(ov.modules.videos.total));
  const undoDot = document.getElementById('undoDot');
  if (undoDot) undoDot.style.display = ov.can_undo ? 'inline-block' : 'none';

  // 视觉模型状态胶囊（支持 Ollama / OpenAI 兼容双提供方）
  const ol = ov.ollama || {};
  const dot = document.getElementById('ollamaDot');
  const txt = document.getElementById('ollamaText');
  if (dot && txt) {
    dot.className = 'status-dot' + (!ol.enabled ? ' muted' : (ol.connected ? '' : ' off'));
    const provTag = ol.provider === 'openai_compat' ? 'API' : 'Ollama';
    if (!ol.enabled) txt.textContent = '视觉模型已关闭';
    else if (ol.connected) txt.textContent = `${provTag} · ${ol.engine}`;
    else txt.textContent = `${provTag} 未连接`;
  }
  if (typeof syncQuickModelSelects === 'function') syncQuickModelSelects(ol);

  // 中断未完成批次提醒
  const uf = Array.isArray(ov.unfinished) ? ov.unfinished[0] : ov.unfinished;
  const ufCard = document.getElementById('unfinishedCard');
  if (ufCard) {
    if (uf && uf.id) {
      ufCard.classList.add('show');
      const extra = Array.isArray(ov.unfinished) && ov.unfinished.length > 1
        ? `（共 ${ov.unfinished.length} 个未完成批次）` : '';
      setTxt('unfinishedText', `上次批次 #${uf.id}（${uf.kind}）中途中断：已完成 ${uf.done}/${uf.total}${extra}，可续跑或整批回滚。`);
    } else {
      ufCard.classList.remove('show');
    }
  }

  // 进度条 + 可点击异常文件入口
  const pr = ov.progress;
  const total = Math.max(1, pr.total);
  const pDone = Math.round(pr.placed * 100 / total);
  const pReady = Math.round(pr.ready * 100 / total);
  const pWait = Math.max(0, 100 - pDone - pReady);
  setTxt('ovPct', `${pr.pct}%`);
  setTxt('ovRemain', `已整理 ${fmtNum(pr.placed)} / ${fmtNum(pr.total)}`);
  const subEl = document.getElementById('ovSub');
  if (subEl) {
    if (pr.total) {
      const failPart = pr.failed > 0
        ? `（<a class="err-link" href="#" onclick="event.preventDefault();openErrorsModal()">异常 ${fmtNum(pr.failed)} 个</a>）`
        : '（无异常文件）';
      subEl.innerHTML = `共 ${fmtNum(pr.total)} 项${failPart}`;
    } else {
      subEl.textContent = '还没有扫描记录。请先添加来源文件夹、选定整理目标目录，然后点右侧「扫描更新」。';
    }
  }
  const setW = (id, w) => { const el = document.getElementById(id); if (el) el.style.width = w; };
  setW('barDone', `${pDone}%`);
  setW('barReady', `${pReady}%`);
  setW('barWait', `${pWait}%`);
  setTxt('lgDone', fmtNum(pr.placed));
  setTxt('lgReady', fmtNum(pr.ready));
  setTxt('lgWait', fmtNum(pr.wait));

  // 来源文件夹列表（带离线盘虚线提示）
  const chips = (ov.sources || []).map((s, idx) => {
    const offline = s.online === false;
    return `
      <span class="src-chip ${offline ? 'offline' : ''}" title="${esc(s.path)}${offline ? '（磁盘当前未接入）' : ''}">
        <span class="src-path-txt">${esc(s.path)}</span>
        ${offline ? `<span class="offline-tag">离线</span>` : ''}
        <button class="disk-tag" onclick="toggleSrcDisk(${idx})" title="点击切换盘型">${s.disk === 'ssd' ? '固态' : '机械'}</button>
        <button class="chip-del" onclick="removeSource(${idx})" title="移出列表">×</button>
      </span>
    `;
  }).join('');
  const srcEl = document.getElementById('srcChips');
  if (srcEl) {
    srcEl.innerHTML = chips + `<button class="btn btn-sm" onclick="addSourceDir()">+ 添加来源</button>`;
  }

  // 目标目录
  const tgtEl = document.getElementById('ovTarget');
  if (tgtEl) {
    tgtEl.textContent = ov.target || '尚未设置';
    tgtEl.title = ov.target || '';
  }
  setTxt('ovFree', ov.target_free_text ? `剩余 ${ov.target_free_text}` : '');

  // 4 张模块卡
  const dm = ov.modules.dups;
  setTxt('mc-dups', fmtNum(dm.groups));
  setTxt('mc-dups-sub', `照片 ${fmtNum(dm.photo_groups)} 组 · 视频 ${fmtNum(dm.video_groups)} 组`);
  setTxt('mc-dups-size', `可释放 ${dm.bytes_text}`);

  const lm = ov.modules.live;
  setTxt('mc-live', fmtNum(lm.pending + lm.confirmed));
  setTxt('mc-live-sub', `确信 ${fmtNum(lm.certain)} 组 · 需核对 ${fmtNum(lm.need)} 组 · 已确认 ${fmtNum(lm.confirmed)} 组`);

  const pm = ov.modules.photos;
  setTxt('mc-photos-wait', fmtNum(pm.wait));
  setTxt('mc-photos-sub', `已分类可搬 ${fmtNum(pm.ready)} 张 / 共 ${fmtNum(pm.total)} 张`);

  const vm = ov.modules.videos;
  setTxt('mc-videos-wait', fmtNum(vm.wait));
  setTxt('mc-videos-sub', `已分类可搬 ${fmtNum(vm.ready)} 个 / 共 ${fmtNum(vm.total)} 个`);
}

async function addSourceDir() {
  try {
    const res = await apiPost('/api/pick-folder', { title: '选择要整理的来源文件夹' });
    if (!res.path) return;
    const added = await apiPost('/api/sources/add', { path: res.path });
    if (added.ok) {
      toast('已添加来源：' + res.path);
      await loadOverview();
      if (document.getElementById('drawer-settings').classList.contains('open')) loadSettings();
    } else if (added.error) {
      toast(added.error);
    }
  } catch (_e) {}
}

async function addManualSourceDir() {
  const inp = document.getElementById('setManualSrcInp');
  const p = (inp ? inp.value : '').trim().replace(/^["']|["']$/g, '');
  if (!p) { toast('请先输入或粘贴文件夹路径'); return; }
  try {
    const added = await apiPost('/api/sources/add', { path: p });
    if (added.ok) {
      if (inp) inp.value = '';
      toast('已添加来源：' + p);
      await loadOverview();
      await loadSettings();
    } else if (added.error) {
      toast(added.error);
    }
  } catch (_e) {}
}

async function removeSource(idx) {
  const srcs = (state.overview && state.overview.sources) || [];
  if (!srcs[idx]) return;
  try {
    await apiPost('/api/sources/remove', { path: srcs[idx].path });
    toast('已移出来源列表（不删任何原文件）');
    await loadOverview();
    if (document.getElementById('drawer-settings').classList.contains('open')) loadSettings();
  } catch (_e) {}
}

async function toggleSrcDisk(idx) {
  const srcs = (state.overview && state.overview.sources) || [];
  if (!srcs[idx]) return;
  const next = srcs[idx].disk === 'ssd' ? 'hdd' : 'ssd';
  try {
    await apiPost('/api/sources/disk', { path: srcs[idx].path, disk: next });
    toast(`已切换为${next === 'ssd' ? '固态盘（并行提速）' : '机械盘（串行护盘）'}`);
    await loadOverview();
    if (document.getElementById('drawer-settings').classList.contains('open')) loadSettings();
  } catch (_e) {}
}

async function pickTargetDir() {
  try {
    const res = await apiPost('/api/pick-folder', { title: '选择整理目标目录' });
    if (!res.path) return;
    await apiPost('/api/target', { path: res.path });
    toast('已设置整理目标：' + res.path);
    await loadOverview();
    if (document.getElementById('drawer-settings').classList.contains('open')) loadSettings();
  } catch (_e) {}
}

async function startScan() {
  const withAi = Boolean(document.getElementById('scanWithAi')?.checked);
  try {
    await apiPost('/api/scan', { with_ai: withAi });
    toast(withAi ? '已启动扫描更新 + AI 视觉识别' : '已启动扫描更新（同大小先去重、同哈希免读 Exif）');
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function startScanOnly() {
  try {
    await apiPost('/api/scan-only', {});
    toast('已启动「仅扫描文件变动」（复用缓存，不跑去重和 AI）');
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function startDedupeOnly() {
  try {
    await apiPost('/api/dedupe-only', {});
    toast('已启动「重新检查重复」（机械盘单线程护盘，复用已有哈希）');
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function startPairOnly() {
  try {
    await apiPost('/api/pair-only', {});
    toast('已启动「用最新规则重新配对」（不重扫磁盘，保留已确认项）');
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

function applyTheme(theme) {
  const t = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', t);
  const el = document.getElementById('themeToggleText');
  if (el) {
    el.innerHTML = t === 'dark'
      ? '<svg class="ico" style="width:14px;height:14px" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/></svg>'
      : '<svg class="ico" style="width:14px;height:14px" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 1 1 9.5 4 6.5 6.5 0 0 0 20 14.5Z"/></svg>';
  }
  try { localStorage.setItem('lp_theme', t); } catch (_e) {}
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme') || 'light';
  applyTheme(cur === 'dark' ? 'light' : 'dark');
}

async function resumeUnfinished() {
  const rawUf = state.overview && state.overview.unfinished;
  const uf = Array.isArray(rawUf) ? rawUf[0] : rawUf;
  if (!uf || !uf.id) return;
  try {
    await apiPost('/api/history/resume', { batch_id: uf.id });
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}

async function rollbackUnfinished() {
  const rawUf = state.overview && state.overview.unfinished;
  const uf = Array.isArray(rawUf) ? rawUf[0] : rawUf;
  if (!uf || !uf.id) return;
  try {
    await apiPost('/api/history/rollback', { batch_id: uf.id });
    state.lastMainRunning = true;
    pollTasks();
  } catch (_e) {}
}
