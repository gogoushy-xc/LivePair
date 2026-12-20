// Livepair v4 Eagle Craft 前端模块：main.js
// ==================== 全局键盘栈（Hardening #1 & #2）与启动 ====================
let _kbdBusy = false;

document.addEventListener('click', (e) => {
  if (!e.target.closest('.popover-menu') && !e.target.closest('#photoColWrap') && !e.target.closest('#photoFilterWrap')) {
    closeAllPopovers();
  }
  const addBox = document.getElementById('addCatBox');
  if (addBox && addBox.classList.contains('open') && !e.target.closest('#addCatBox') && !e.target.closest('[onclick*="toggleInlineAddCat"]')) {
    addBox.classList.remove('open');
  }
});

document.addEventListener('keydown', (e) => {
  const target = e.target;
  const tag = (target && target.tagName || '').toLowerCase();
  const isEditable = tag === 'input' || tag === 'textarea' || tag === 'select' || (target && target.isContentEditable);

  // Ctrl/Cmd + K 呼出快速查找命令面板
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    const cm = document.getElementById('cmdMask');
    if (cm && cm.classList.contains('open')) closeCmdPalette();
    else openCmdPalette();
    return;
  }

  // Tab 焦点锁：命令面板 / 模态框 / 抽屉打开时阻止 Tab 穿透到背后画布
  if (e.key === 'Tab') {
    const activeDialog =
      document.querySelector('#cmdMask.open .cmd-box') ||
      document.querySelector('#modalMask.open #modalBox') ||
      document.querySelector('.drawer.open');
    if (activeDialog && typeof _getFocusable === 'function') {
      const focusables = _getFocusable(activeDialog);
      if (focusables.length) {
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && (document.activeElement === first || !activeDialog.contains(document.activeElement))) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && (document.activeElement === last || !activeDialog.contains(document.activeElement))) {
          e.preventDefault();
          first.focus();
        }
      }
      return;
    }
  }

  if (isEditable) {
    if (e.key === 'Escape') {
      if (target && target.closest && target.closest('#modalBox')) { closeModal(); return; }
      if (target && target.closest && target.closest('.drawer.open')) { closeDrawers(); return; }
      target.blur();
    }
    return;
  }

  const modalMask = document.getElementById('modalMask');
  const drawerMask = document.getElementById('drawerMask');
  const modalOpen = Boolean(modalMask && modalMask.classList.contains('open'));
  const drawerOpen = Boolean(drawerMask && drawerMask.classList.contains('open'));
  const inPhotoLightbox = modalOpen && state.lightboxPhotoId != null;

  // Hardening #2: Esc 严格逐层关闭（菜单 → 命令面板 → 弹窗/大图 → 抽屉 → 清空多选）
  if (e.key === 'Escape') {
    if (closeAllPopovers()) return;
    const cm = document.getElementById('cmdMask');
    if (cm && cm.classList.contains('open')) { closeCmdPalette(); return; }
    if (modalOpen) { closeModal(); return; }
    if (drawerOpen) { closeDrawers(); return; }
    if (state.view === 'photos' && state.photoSelected.size > 0) {
      clearPhotoSel();
    } else if (state.view === 'dups' && state.dupSelected.size > 0) {
      clearDupSel();
    } else if (state.view === 'live' && (state.liveSelected.size > 0 || state.liveConflictChecked.size > 0)) {
      clearLiveSel();
    } else if (state.view === 'videos' && state.videoSelected.size > 0) {
      clearVideoSel();
    }
    return;
  }

  // 照片大图灯箱内专属快捷键：← / → 切图、Space 关闭、+/- / 0 缩放、R 旋转、F 定位、1~9 秒标分类
  if (inPhotoLightbox) {
    if (e.key === 'ArrowLeft') { e.preventDefault(); stepPhotoLightbox(-1); return; }
    if (e.key === 'ArrowRight') { e.preventDefault(); stepPhotoLightbox(1); return; }
    if (e.key === ' ') { e.preventDefault(); closeModal(); return; }
    if (e.key === '+' || e.key === '=') { e.preventDefault(); lbZoom(0.25); return; }
    if (e.key === '-') { e.preventDefault(); lbZoom(-0.25); return; }
    if (e.key === '0') { e.preventDefault(); lbResetView(); return; }
    if (e.key.toLowerCase() === 'r' && !e.ctrlKey && !e.metaKey) { e.preventDefault(); lbRotate(90); return; }
    if (e.key.toLowerCase() === 'f' && !e.ctrlKey && !e.metaKey) { e.preventDefault(); openInSystem(state.lightboxPhotoId, true); return; }
    if (/^[1-9]$/.test(e.key) && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      const cats = getEnabledPhotoCats();
      const cat = cats[Number(e.key) - 1];
      if (cat) relabelPhotos(cat.key, [state.lightboxPhotoId], true);
      return;
    }
    return;
  }

  // Hardening #1: 任意弹窗、抽屉或命令面板打开时一律屏蔽画布全局快捷键
  const cmdOpen = Boolean(document.getElementById('cmdMask')?.classList.contains('open'));
  if (cmdOpen || modalOpen || drawerOpen || e.isComposing) return;

  // Ctrl+Z 撤销照片改类
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z' && state.view === 'photos') {
    e.preventDefault();
    undoPhotoRelabel();
    return;
  }
  // Ctrl+A 全选本页照片
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a' && state.view === 'photos') {
    e.preventDefault();
    selectPhotoPage();
    return;
  }

  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const isInteractive = tag === 'button' || tag === 'a' || tag === 'video';

  // [ / ] 折叠左右栏，? 呼出快捷键一览
  if (e.key === '[') { toggleLeftSidebar(); return; }
  if (e.key === ']' && state.view === 'photos') { toggleInspector(); return; }
  if (e.key === '?' && typeof openShortcutsModal === 'function') { e.preventDefault(); openShortcutsModal(); return; }

  // 照片视图快捷键：1~9 改类，Space 预览首个已选项
  if (state.view === 'photos' && state.photoSelected.size > 0) {
    if (/^[1-9]$/.test(e.key)) {
      if (e.repeat) return;
      const cats = getEnabledPhotoCats();
      const cat = cats[Number(e.key) - 1];
      if (cat) {
        e.preventDefault();
        relabelPhotos(cat.key);
      }
    } else if (e.key === ' ' && !isInteractive) {
      e.preventDefault();
      const firstId = state.photoSelected.values().next().value;
      if (firstId) openLightbox(firstId);
    }
  } else if (state.view === 'videos' && state.videoSelected.size > 0 && e.key === ' ' && !isInteractive) {
    e.preventDefault();
    const firstId = state.videoSelected.values().next().value;
    if (firstId) openLightbox(firstId);
  } else if (state.view === 'live' && state.liveDarkroom) {
    const items = (state.liveData && state.liveData.items) || [];
    if (!items.length) return;
    const cur = items[state.liveDarkroomIdx] || items[0];
    if (e.key === 'ArrowRight' && !isInteractive) { e.preventDefault(); setLiveDarkroomIdx(state.liveDarkroomIdx + 1); }
    else if (e.key === 'ArrowLeft' && !isInteractive) { e.preventDefault(); setLiveDarkroomIdx(state.liveDarkroomIdx - 1); }
    else if (e.key === 'Enter' && !isInteractive) {
      if (e.repeat || _kbdBusy) return;
      e.preventDefault();
      darkroomMoveCurrent(cur.id);
    } else if (e.key.toLowerCase() === 's' && !isInteractive) {
      if (e.repeat || _kbdBusy) return;
      e.preventDefault();
      _kbdBusy = true;
      Promise.resolve(darkroomSkipCurrent(cur.id)).finally(() => { _kbdBusy = false; });
    } else if (e.key === 'Backspace') {
      if (e.repeat || _kbdBusy) return;
      e.preventDefault();
      _kbdBusy = true;
      Promise.resolve(darkroomSplitCurrent(cur.id)).finally(() => { _kbdBusy = false; });
    }
  } else if (state.view === 'dups' && !isInteractive) {
    const groups = (state.dupData && state.dupData.groups) || [];
    if (!groups.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setDupFocus((state.dupFocusIdx || 0) + 1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setDupFocus((state.dupFocusIdx || 0) - 1);
    } else if (e.key === ' ') {
      e.preventDefault();
      const g = groups[state.dupFocusIdx || 0];
      if (g) toggleDupGroup(g.id);
    } else if (e.key === 'Tab') {
      e.preventDefault();
      cycleFocusedDupKeeper();
    }
  }
});

// ==================== 初始化 ====================
async function boot() {
  try { applyTheme(localStorage.getItem('lp_theme') || 'light'); } catch (_e) { applyTheme('light'); }
  try {
    if (localStorage.getItem('lp_sidebar_collapsed') === '1') {
      document.getElementById('appSidebar')?.classList.add('collapsed');
    }
  } catch (_e) {}
  try {
    const savedZoom = localStorage.getItem('lp_thumb_size');
    if (savedZoom) {
      setPhotoThumbSize(savedZoom);
      const sl = document.getElementById('photoZoomSlider');
      if (sl) sl.value = savedZoom;
    }
  } catch (_e) {}

  setInterval(() => {
    apiPost('/api/heartbeat', {}, true).catch(() => {});
  }, 2500);

  pollTasks();
  try {
    const s = await apiGet('/api/settings');
    state.settings = s;
    if (Array.isArray(s.photo_categories)) syncPhotoCategories(s.photo_categories);
    if (Array.isArray(s.columns_photos) && s.columns_photos.length) {
      state.photoCols = s.columns_photos;
    }
  } catch (_e) {}

  await loadOverview();
}

boot();

// ==================== Ctrl+K 快速查找命令面板 ====================
let _cmdIdx = 0;
function _getCmdItems() {
  const base = [
    { label: '概览', kbd: '视图', run: () => goView('overview') },
    { label: '照片画布', kbd: '视图', run: () => goView('photos') },
    { label: '动态照片（实况）', kbd: '视图', run: () => goView('live') },
    { label: '重复文件清理', kbd: '视图', run: () => goView('dups') },
    { label: '视频分类', kbd: '视图', run: () => goView('videos') },
    { label: '扫描更新（全量刷新）', kbd: '动作', run: () => startScan() },
    { label: '快速扫描（仅变动）', kbd: '动作', run: () => startScanOnly() },
    { label: '一键归档当前可靠项', kbd: '动作', run: () => openOneClickModal() },
    { label: '重新检查重复文件', kbd: '动作', run: () => startDedupeOnly() },
    { label: '重新配对动态照片', kbd: '动作', run: () => startPairOnly() },
    { label: '打开整理记录与撤回', kbd: '抽屉', run: () => openDrawer('history') },
    { label: '视觉模型与 API 设置', kbd: '设置', run: () => openDrawer('settings', 'ai') },
    { label: '目录与安全设置', kbd: '设置', run: () => openDrawer('settings', 'dirs') },
    { label: '新增照片分类', kbd: '分类', run: () => toggleInlineAddCat() },
    { label: '切换深浅外观', kbd: '主题', run: () => toggleTheme() },
    { label: '快捷键一览', kbd: '?', run: () => openShortcutsModal() },
    ...(state.photoCategories || []).map(c => ({
      label: `分类：${c.name}`,
      kbd: '跳转',
      run: () => jumpPhotoCat(c.key),
    })),
  ];
  const q = (document.getElementById('cmdInp')?.value || '').trim().toLowerCase();
  return q ? base.filter(x => x.label.toLowerCase().includes(q) || (x.kbd || '').toLowerCase().includes(q)) : base;
}

let _cmdReturnFocus = null;

function openCmdPalette() {
  const m = document.getElementById('cmdMask');
  const inp = document.getElementById('cmdInp');
  if (!m || !inp) return;
  if (!m.classList.contains('open')) _cmdReturnFocus = document.activeElement;
  _cmdIdx = 0;
  inp.value = '';
  m.classList.add('open');
  _renderCmdList();
  setTimeout(() => inp.focus(), 20);
}

function closeCmdPalette() {
  const m = document.getElementById('cmdMask');
  const wasOpen = Boolean(m && m.classList.contains('open'));
  m?.classList.remove('open');
  if (wasOpen && typeof _restoreFocusEl === 'function') {
    const target = _cmdReturnFocus;
    _cmdReturnFocus = null;
    _restoreFocusEl(target);
  }
}

function _renderCmdList() {
  const list = _getCmdItems();
  _cmdIdx = Math.max(0, Math.min(_cmdIdx, Math.max(0, list.length - 1)));
  const host = document.getElementById('cmdList');
  if (!host) return;
  host.innerHTML = list.map((it, i) => `
    <div class="cmd-row ${i === _cmdIdx ? 'active' : ''}" onclick="_execCmd(${i})">
      <span>${esc(it.label)}</span>
      ${it.kbd ? `<span class="cmd-kbd">${esc(it.kbd)}</span>` : ''}
    </div>`).join('') || `<div style="padding:12px;color:var(--dim);font-size:12px">无匹配项</div>`;
}

function _execCmd(i) {
  const list = _getCmdItems();
  if (list[i]) { closeCmdPalette(); list[i].run(); }
}

(function bindCmdInp() {
  const inp = document.getElementById('cmdInp');
  if (!inp) return;
  inp.addEventListener('input', () => { _cmdIdx = 0; _renderCmdList(); });
  inp.addEventListener('keydown', (e) => {
    const len = Math.max(1, _getCmdItems().length);
    if (e.key === 'ArrowDown') { e.preventDefault(); _cmdIdx = (_cmdIdx + 1) % len; _renderCmdList(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); _cmdIdx = (_cmdIdx - 1 + len) % len; _renderCmdList(); }
    else if (e.key === 'Enter') { e.preventDefault(); _execCmd(_cmdIdx); }
    else if (e.key === 'Escape') { e.preventDefault(); closeCmdPalette(); }
  });
})();
