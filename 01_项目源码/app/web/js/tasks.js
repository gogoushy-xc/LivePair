// Livepair Studio v3 前端模块：tasks.js
// ==================== 任务轮询与全局状态 ====================
function _pruneSet(selSet, validIds) {
  const valid = new Set(validIds || []);
  for (const id of Array.from(selSet)) {
    if (!valid.has(id)) selSet.delete(id);
  }
}

async function pollTasks() {
  if (state.pollInFlight) {
    state.pollPending = true;
    return;
  }
  state.pollInFlight = true;
  state.pollPending = false;
  clearTimeout(state.pollTimer);
  try {
    const snap = await apiGet('/api/tasks');
    state.tasks = snap;
    renderTaskBars(snap);

    const mainNow = Boolean(snap.main && snap.main.running);
    const aiNow = Boolean(snap.ai && snap.ai.running);
    const batchNo = Number((snap.ai && snap.ai.batch_no) || 0);
    const mainFinSeq = Number((snap.main && snap.main.finished_seq) || 0);
    const aiFinSeq = Number((snap.ai && snap.ai.finished_seq) || 0);
    const mainStage = String((snap.main && snap.main.stage) || '');

    if (!state.tasksSynced) {
      // 首屏首次同步：对齐后端当前计数，避免误弹历史完成 toast
      state.tasksSynced = true;
      state.lastMainRunning = mainNow;
      state.lastAiRunning = aiNow;
      state.lastAiBatchNo = batchNo;
      state.lastMainFinishedSeq = mainFinSeq;
      state.lastAiFinishedSeq = aiFinSeq;
      state.lastMainStage = mainStage;
    } else {
      const prevMain = state.lastMainRunning;
      const prevAi = state.lastAiRunning;
      const prevBatch = state.lastAiBatchNo;
      const prevMainFin = state.lastMainFinishedSeq;
      const prevAiFin = state.lastAiFinishedSeq;
      const prevMainStage = state.lastMainStage;

      // 先更新状态，避免异步刷新期间重入误判
      state.lastMainRunning = mainNow;
      state.lastAiRunning = aiNow;
      state.lastAiBatchNo = batchNo;
      state.lastMainFinishedSeq = mainFinSeq;
      state.lastAiFinishedSeq = aiFinSeq;
      state.lastMainStage = mainStage;

      const mainFinished = (mainFinSeq > prevMainFin) || (prevMain && !mainNow);
      if (mainFinished) {
        if (snap.main.ok) toast(snap.main.summary || '操作完成');
        else toast('出错：' + (snap.main.error || '执行失败'), 4200);
        await refreshCurrentAndOverview();
        const histDrawer = document.getElementById('drawer-history');
        if (histDrawer && histDrawer.classList.contains('open')) {
          await loadHistory(true);
        }
      } else if (mainNow && mainStage && mainStage !== prevMainStage) {
        await loadOverview();
      }

      const aiFinished = (aiFinSeq > prevAiFin) || (prevAi && !aiNow);
      if (aiFinished || (aiNow && batchNo > prevBatch)) {
        if (aiFinished) {
          if (snap.ai.error) toast('AI 识别失败：' + snap.ai.error, 4200);
          else toast(snap.ai.summary || 'AI 识别完成');
        }
        await loadOverview();
        if (state.view === 'photos') {
          if (state.photoSelected.size > 0) {
            state.photoPendingRefresh = true;
            renderTaskBars(snap);
          } else {
            state.photoPendingRefresh = false;
            await loadPhotos(state.photoPage);
          }
        } else if (state.view === 'videos') {
          if (state.videoSelected.size === 0) {
            await loadVideos(state.videoPage);
          }
        }
      }
    }

    const nextMs = (mainNow || aiNow) ? 650 : 2800;
    state.pollTimer = setTimeout(pollTasks, nextMs);
  } catch (_e) {
    state.pollTimer = setTimeout(pollTasks, 3000);
  } finally {
    state.pollInFlight = false;
    if (state.pollPending) {
      state.pollPending = false;
      clearTimeout(state.pollTimer);
      state.pollTimer = setTimeout(pollTasks, 0);
    }
  }
}

function renderTaskBars(snap) {
  const m = snap.main || {};
  const banner = document.getElementById('taskBanner');
  if (m.running) {
    banner.classList.add('show');
    document.getElementById('tbTitle').textContent = `${m.name || '处理中'}${m.stage ? ' · ' + m.stage : ''}`;
    document.getElementById('tbFill').style.width = `${m.pct || 0}%`;
    document.getElementById('tbPct').textContent = m.total > 0
      ? `${m.pct || 0}%（${fmtNum(m.done || 0)}/${fmtNum(m.total)}）`
      : `${m.pct || 0}%`;
    document.getElementById('tbNote').textContent = m.note || '';
  } else {
    banner.classList.remove('show');
  }
  const scanBtn = document.getElementById('scanBtn');
  if (scanBtn) {
    scanBtn.disabled = Boolean(m.running);
    scanBtn.textContent = (m.running && m.kind === 'scan') ? '扫描中…' : '扫描更新';
  }

  // AI 进度条（照片/视频）
  const ai = snap.ai || {};
  const photoBar = document.getElementById('photoAiBar');
  const videoBar = document.getElementById('videoAiBar');
  const photoAiBtn = document.getElementById('photoAiBtn');
  const videoAiBtn = document.getElementById('videoAiBtn');

  const isPhotoAi = ai.media === 'photo' && (
    ai.running ||
    state.photoPendingRefresh ||
    (ai.last_batch_ids && ai.last_batch_ids.length > 0 && state.photoBatchOnly)
  );
  const refreshBtn = document.getElementById('aiRefreshBtn');
  if (refreshBtn) refreshBtn.style.display = state.photoPendingRefresh ? 'inline-flex' : 'none';
  if (ai.running && ai.media === 'photo') {
    photoBar.classList.add('show');
    const stText = ai.paused
      ? `已暂停 · 第 ${ai.batch_no || 1} 批`
      : `AI 识别中 · 第 ${Math.max(1, ai.batch_no || 1)} 批 ${fmtEta(ai.eta_sec)}`;
    document.getElementById('aiStatusText').textContent = stText.trim();
    document.getElementById('aiFill').style.width = `${ai.pct || 0}%`;
    document.getElementById('aiCountText').textContent = `${fmtNum(ai.done)} / ${fmtNum(ai.total)}`;
    document.getElementById('aiPauseBtn').textContent = ai.paused ? '继续' : '暂停';
    const batchBtn = document.getElementById('aiBatchBtn');
    if (ai.last_batch_ids && ai.last_batch_ids.length) {
      batchBtn.style.display = 'inline-flex';
      batchBtn.textContent = state.photoBatchOnly ? '看全部（退出只看本批）' : `只看刚跑完的 ${ai.last_batch_ids.length} 张`;
    } else {
      batchBtn.style.display = 'none';
    }
  } else if (isPhotoAi) {
    photoBar.classList.add('show');
    document.getElementById('aiStatusText').textContent = state.photoPendingRefresh
      ? '后台已新识别完一批照片'
      : '正在筛选刚跑完的一批';
    document.getElementById('aiFill').style.width = '100%';
    document.getElementById('aiCountText').textContent = ai.last_batch_ids ? `${ai.last_batch_ids.length} 张` : '';
    const batchBtn = document.getElementById('aiBatchBtn');
    batchBtn.style.display = state.photoBatchOnly ? 'inline-flex' : 'none';
    batchBtn.textContent = '退出只看本批';
  } else {
    photoBar.classList.remove('show');
  }
  const aiPauseBtn = document.getElementById('aiPauseBtn');
  if (aiPauseBtn) {
    aiPauseBtn.style.display = (ai.running && ai.media === 'photo') ? 'inline-flex' : 'none';
    const stopBtn = aiPauseBtn.nextElementSibling;
    if (stopBtn) stopBtn.style.display = (ai.running && ai.media === 'photo') ? 'inline-flex' : 'none';
  }

  if (ai.running && ai.media === 'video') {
    videoBar.classList.add('show');
    const vt = ai.paused ? '视频分析已暂停' : `视频抽帧分析中 ${fmtEta(ai.eta_sec)}`;
    document.getElementById('vAiStatusText').textContent = vt.trim();
    document.getElementById('vAiFill').style.width = `${ai.pct || 0}%`;
    document.getElementById('vAiCountText').textContent = `${fmtNum(ai.done)} / ${fmtNum(ai.total)}`;
    document.getElementById('vAiPauseBtn').textContent = ai.paused ? '继续' : '暂停';
  } else {
    videoBar.classList.remove('show');
  }

  if (photoAiBtn) photoAiBtn.disabled = Boolean(ai.running);
  if (videoAiBtn) videoAiBtn.disabled = Boolean(ai.running);
  const photoAiSelBtn = document.getElementById('photoAiSelBtn');
  const videoAiSelBtn = document.getElementById('videoAiSelBtn');
  if (photoAiSelBtn) photoAiSelBtn.disabled = Boolean(ai.running) || state.photoSelected.size === 0;
  if (videoAiSelBtn) videoAiSelBtn.disabled = Boolean(ai.running) || state.videoSelected.size === 0;
}

async function stopMainTask() {
  try {
    await apiPost('/api/tasks/stop', {});
    toast('正在停止当前任务…');
  } catch (_e) {}
}

async function togglePauseAi() {
  const paused = Boolean(state.tasks.ai && state.tasks.ai.paused);
  try {
    await apiPost(paused ? '/api/ai/resume' : '/api/ai/pause', {});
    pollTasks();
  } catch (_e) {}
}

async function stopAi() {
  try {
    await apiPost('/api/ai/stop', {});
    toast('正在停止 AI 识别，已识别结果已落库');
  } catch (_e) {}
}

async function refreshCurrentAndOverview() {
  await loadOverview();
  if (state.view === 'dups') await loadDups(state.dupPage);
  else if (state.view === 'live') await loadLive(state.livePage);
  else if (state.view === 'photos') await loadPhotos(state.photoPage);
  else if (state.view === 'videos') await loadVideos(state.videoPage);
}

