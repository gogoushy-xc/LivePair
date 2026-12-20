// Livepair Studio v3 前端模块：ollama_wizard.js（跨电脑 Ollama 安装与模型下载向导）

let _pullPollTimer = null;
let _pullPollEpoch = 0;

function _fmtBytes(b) {
  const n = Number(b || 0);
  if (n <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let v = n, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

async function ensureOllamaOrWizard() {
  try {
    const env = await apiGet('/api/ollama/env');
    if (env && env.running && env.has_current_model) return true;
    openOllamaWizard(env);
    return false;
  } catch (_e) {
    openOllamaWizard(null);
    return false;
  }
}

async function openOllamaWizard(prefetchedEnv = null) {
  showModal(
    '<div class="modal-head"><div class="modal-title">AI 视觉模型引导向导</div>' +
    '<button class="btn btn-ghost btn-sm" onclick="closeOllamaWizard()">关闭</button></div>' +
    '<div class="modal-body"><div class="empty">正在检测本机 Ollama 与硬件配置…</div></div>'
  );
  try {
    const env = prefetchedEnv || await apiGet('/api/ollama/env');
    renderOllamaWizard(env);
  } catch (_e) {
    renderOllamaWizard(null);
  }
}

function renderOllamaWizard(env) {
  if (!env) {
    _stopPullPolling();
    showModal(
      '<div class="modal-head"><div class="modal-title">AI 视觉模型引导向导</div>' +
      '<button class="btn btn-ghost btn-sm" onclick="closeOllamaWizard()">关闭</button></div>' +
      '<div class="modal-body"><div class="empty">检测本机 Ollama 状态失败，请确认软件服务正常后重试。</div></div>' +
      '<div class="modal-foot"><button class="btn btn-sm" onclick="openOllamaWizard()">重新检测</button>' +
      '<button class="btn btn-sm" onclick="closeOllamaWizard()">关闭</button></div>'
    );
    return;
  }
  const hw = env.hardware || {};
  const pull = env.pull || {};
  const recName = hw.recommended_model || 'qwen3.5:4b';
  const models = env.recommended_models || [];
  const installedSet = new Set(env.models || []);

  const stepBadge = (done, active, label) =>
    `<span class="ow-step ${done ? 'done' : (active ? 'active' : '')}">${done ? '✓ ' : ''}${label}</span>`;

  const s1Done = !!env.installed;
  const s2Done = !!env.running;
  const s3Done = !!env.has_current_model;

  let actionHtml = '';
  if (!env.installed) {
    actionHtml = `
      <div class="ow-card">
        <div class="ow-title">第 1 步：安装本机 Ollama（仅需一次）</div>
        <div class="ow-desc">本软件不内置 2GB+ 显卡库和模型，改由轻量级本机 Ollama 统一管理，换电脑也能几分钟装好。</div>
        <div class="ow-actions">
          ${env.has_winget ? '<button class="btn btn-primary" onclick="wizardInstallOllama(\'winget\')">一键安装 Ollama（winget）</button>' : ''}
          <button class="btn ${env.has_winget ? '' : 'btn-primary'}" onclick="wizardInstallOllama('browser')">打开官方下载页</button>
          <button class="btn" onclick="openOllamaWizard()">我已装好，重新检测</button>
        </div>
      </div>`;
  } else if (!env.running) {
    actionHtml = `
      <div class="ow-card">
        <div class="ow-title">第 2 步：启动本机 Ollama 服务</div>
        <div class="ow-desc">已检测到本机安装路径：<code>${esc(env.exe_path || 'ollama')}</code>，但后台服务尚未启动。</div>
        <div class="ow-actions">
          <button class="btn btn-primary" onclick="wizardStartOllama()">▶ 一键启动 Ollama</button>
          <button class="btn" onclick="openOllamaWizard()">重新检测</button>
        </div>
      </div>`;
  } else {
    const modelRows = models.map(m => {
      const has = installedSet.has(m.name) || installedSet.has(m.name + ':latest');
      const isRec = m.name === recName;
      return `
        <div class="ow-model-row ${isRec ? 'rec' : ''}">
          <div style="flex:1;min-width:0">
            <div style="font-weight:600;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span>${esc(m.title)}</span>
              ${isRec ? '<span class="ow-tag">推荐本机</span>' : ''}
              ${has ? '<span class="ow-tag ok">已安装</span>' : ''}
              <span style="font-size:12px;color:var(--dim)">${esc(m.size)}</span>
            </div>
            <div style="font-size:12px;color:var(--mid);margin-top:3px">${esc(m.desc)}</div>
          </div>
          <div style="display:flex;gap:6px;flex-shrink:0">
            ${has
              ? `<button class="btn btn-sm btn-primary" data-model="${esc(m.name)}" onclick="wizardUseModel(this.dataset.model)">选用此模型</button>`
              : `<button class="btn btn-sm btn-primary" data-model="${esc(m.name)}" ${pull.running ? 'disabled' : ''} onclick="wizardPullModel(this.dataset.model)">⬇ 下载并启用</button>`}
          </div>
        </div>`;
    }).join('');

    const pullBox = (pull.running || pull.status || pull.error) ? `
      <div class="ow-pull-box" id="owPullBox">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
          <strong id="owPullTitle">${esc(pull.model ? '模型：' + pull.model : '下载状态')}</strong>
          <span id="owPullPct" style="font-variant-numeric:tabular-nums">${Number(pull.pct || 0).toFixed(1)}%</span>
        </div>
        <div class="tb-track" style="height:7px"><div class="tb-fill" id="owPullFill" style="width:${Number(pull.pct || 0)}%"></div></div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:6px;font-size:12px;color:var(--mid)">
          <span id="owPullStatus">${esc(pull.error || pull.status || '')}</span>
          <span>${pull.total ? `${_fmtBytes(pull.completed)} / ${_fmtBytes(pull.total)}` : ''}${pull.speed_bps ? ` · ${_fmtBytes(pull.speed_bps)}/s` : ''}</span>
        </div>
        ${pull.running ? '<div style="margin-top:8px"><button class="btn btn-sm" onclick="wizardCancelPull()">取消下载</button></div>' : ''}
      </div>` : '';

    actionHtml = `
      <div class="ow-card">
        <div class="ow-title">第 3 步：选择或下载视觉模型（软件内直拉，无需敲命令）</div>
        <div class="ow-desc">当前服务正常（${esc(env.base_url)}），已装模型 ${installedSet.size} 个。</div>
        ${pullBox}
        <div class="ow-model-list">${modelRows}</div>
      </div>`;
  }

  const html = `
    <div class="modal-head" id="owWizardRoot">
      <div class="modal-title">AI 视觉模型引导向导</div>
      <button class="btn btn-ghost btn-sm" onclick="closeOllamaWizard()">关闭</button>
    </div>
    <div class="modal-body" style="display:flex;flex-direction:column;gap:12px">
      <div class="ow-steps">
        ${stepBadge(s1Done, !s1Done, '1. 安装 Ollama')}
        ${stepBadge(s2Done, s1Done && !s2Done, '2. 启动服务')}
        ${stepBadge(s3Done, s2Done && !s3Done, '3. 拉取视觉模型')}
      </div>
      <div class="ow-hw">
        <span>本机硬件：<strong>${esc(hw.gpu_name || '未知')}</strong>${hw.vram_gb ? `（显存 ${hw.vram_gb} GB）` : ''}${hw.ram_gb ? ` · 内存 ${hw.ram_gb} GB` : ''}</span>
        <span>推荐模型：<strong>${esc(recName)}</strong></span>
      </div>
      ${actionHtml}
    </div>
    <div class="modal-foot" style="justify-content:space-between">
      <button class="btn btn-ghost btn-sm" onclick="wizardSkipOffline()">暂不装 AI，先用纯离线去重/实况/规则分类</button>
      <div style="display:flex;gap:8px">
        <button class="btn btn-sm" onclick="openOllamaWizard()">刷新状态</button>
        <button class="btn btn-sm" onclick="closeOllamaWizard()">完成</button>
      </div>
    </div>`;
  showModal(html);

  if (pull.running) _startPullPolling();
  else _stopPullPolling();
}

function closeOllamaWizard() {
  _stopPullPolling();
  closeModal();
}

async function wizardInstallOllama(mode) {
  try {
    const r = await apiPost('/api/ollama/install', { mode });
    toast((r && r.message) || '已触发安装引导');
  } catch (_e) {}
}

async function wizardStartOllama() {
  toast('正在后台启动 Ollama…');
  try {
    const r = await apiPost('/api/ollama/start', {});
    toast((r && r.message) || (r && r.ok ? 'Ollama 已启动' : '启动未响应'));
    if (r && r.env) renderOllamaWizard(r.env);
    else openOllamaWizard();
    if (typeof loadOverview === 'function') loadOverview();
  } catch (_e) {
    openOllamaWizard();
  }
}

async function wizardUseModel(modelName) {
  if (!modelName) return;
  try {
    await apiPost('/api/settings', { vision_engine: modelName, vision_enabled: true });
    toast(`已切换并启用模型：${modelName}`);
    closeOllamaWizard();
    if (typeof loadOverview === 'function') loadOverview();
  } catch (_e) {}
}

async function wizardPullModel(modelName) {
  if (!modelName) return;
  try {
    const r = await apiPost('/api/ollama/pull', { model: modelName });
    if (!r || !r.ok) {
      toast((r && r.message) || '启动下载失败');
      return;
    }
    toast(`开始下载 ${modelName}…`);
    openOllamaWizard();
  } catch (_e) {}
}

async function wizardCancelPull() {
  _stopPullPolling();
  try {
    await apiPost('/api/ollama/pull/cancel', {});
    toast('已取消模型下载');
  } catch (_e) {}
  if (document.getElementById('owWizardRoot')) openOllamaWizard();
}

function wizardSkipOffline() {
  closeOllamaWizard();
  toast('已进入纯离线模式：去重、实况配对、EXIF 与屏幕规则分类均可正常使用');
}

function _stopPullPolling() {
  _pullPollEpoch += 1;
  if (_pullPollTimer) {
    clearTimeout(_pullPollTimer);
    _pullPollTimer = null;
  }
}

function _startPullPolling() {
  _stopPullPolling();
  const epoch = _pullPollEpoch;
  const tick = async () => {
    if (epoch !== _pullPollEpoch) return;
    let p = null;
    try {
      p = await apiGet('/api/ollama/pull/status');
    } catch (_e) {
      if (epoch === _pullPollEpoch && document.getElementById('owWizardRoot')) {
        _pullPollTimer = setTimeout(tick, 2000);
      }
      return;
    }
    if (epoch !== _pullPollEpoch || !p) return;
    const wizardOpen = Boolean(document.getElementById('owWizardRoot'));
    const fill = document.getElementById('owPullFill');
    const pct = document.getElementById('owPullPct');
    const st = document.getElementById('owPullStatus');
    if (fill) fill.style.width = `${Number(p.pct || 0)}%`;
    if (pct) pct.textContent = `${Number(p.pct || 0).toFixed(1)}%`;
    if (st) st.textContent = p.error || p.status || '';
    if (!p.running) {
      _stopPullPolling();
      if (p.done && p.model) {
        try {
          await apiPost('/api/settings', { vision_engine: p.model, vision_enabled: true }, true);
          toast(`${p.model} 下载完成并已自动启用`);
        } catch (_e) {
          toast(`${p.model} 下载完成，请在向导中手动选用`);
        }
        if (typeof loadOverview === 'function') loadOverview();
      }
      // 仅当向导仍在打开态时刷新向导，绝不劫持用户正在操作的其他弹窗
      if (wizardOpen && document.getElementById('owWizardRoot')) {
        openOllamaWizard();
      }
      return;
    }
    if (wizardOpen) {
      _pullPollTimer = setTimeout(tick, 1000);
    } else {
      _stopPullPolling();
    }
  };
  _pullPollTimer = setTimeout(tick, 1000);
}
