import * as api from './api.js';
import { connectRunSSE, disconnectRunSSE } from './sse.js';
import { formatElapsed, formatTime, escapeHtml, repoShortName } from './utils.js';

let _containerEl = null;
let _callbacks = {};
let _currentTaskId = null;
let _expanded = false;

export function initDrawer(containerEl, callbacks) {
  _containerEl = containerEl;
  _callbacks = callbacks;
  containerEl.innerHTML = `
    <div class="drawer-overlay" id="drawerOverlay"></div>
    <div class="drawer" id="drawer">
      <div class="drawer-header" id="drawerHeader"></div>
      <div class="drawer-progress" id="drawerProgress"></div>
      <div class="drawer-tabs">
        <button class="drawer-tab active" data-tab="logs">Logs</button>
        <button class="drawer-tab" data-tab="artifacts">Artefatos</button>
        <button class="drawer-tab" data-tab="config">Config</button>
      </div>
      <div class="drawer-body">
        <div class="drawer-tab-content active" id="tabLogs"></div>
        <div class="drawer-tab-content" id="tabArtifacts"></div>
        <div class="drawer-tab-content" id="tabConfig"></div>
      </div>
      <div class="drawer-quick-actions" id="drawerActions"></div>
    </div>
  `;

  containerEl.querySelector('#drawerOverlay').addEventListener('click', () => closeDrawer());
  containerEl.querySelectorAll('.drawer-tab').forEach(tab => {
    tab.addEventListener('click', () => switchTab(tab.dataset.tab));
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && _currentTaskId) closeDrawer();
  });
}

export async function openDrawer(taskId) {
  _currentTaskId = taskId;
  _expanded = false;

  const drawer = _containerEl.querySelector('#drawer');
  const overlay = _containerEl.querySelector('#drawerOverlay');
  drawer.classList.remove('expanded');
  drawer.classList.add('open');
  overlay.classList.add('open');
  document.querySelector('.board')?.classList.add('drawer-open');

  try {
    const run = await api.fetchRunDetail(taskId);
    renderHeader(run);
    renderProgress(run.steps || []);
    renderQuickActions(run);
    renderConfig(run);

    const logs = [];
    if (run.steps) {
      for (const step of run.steps) {
        if (step.logs) logs.push(...step.logs);
      }
    }
    if (run.logs) logs.push(...run.logs);
    renderLogs(logs);

    const files = await api.fetchContextFiles(taskId).catch(() => []);
    renderArtifacts(files);

    connectRunSSE(taskId, {
      onStep: onStepUpdate,
      onLog: onLogLine,
      onRun: onRunUpdate,
      onCheckpoint: onCheckpointEvent,
    });
  } catch (e) {
    console.error('Failed to load run:', e);
  }

  if (_callbacks.onOpen) _callbacks.onOpen(taskId);
}

export function closeDrawer() {
  if (!_currentTaskId) return;
  disconnectRunSSE();
  const drawer = _containerEl.querySelector('#drawer');
  const overlay = _containerEl.querySelector('#drawerOverlay');
  drawer.classList.remove('open', 'expanded');
  overlay.classList.remove('open');
  document.querySelector('.board')?.classList.remove('drawer-open', 'drawer-expanded');
  if (_callbacks.onClose) _callbacks.onClose(_currentTaskId);
  _currentTaskId = null;
}

export function toggleExpand() {
  _expanded = !_expanded;
  const drawer = _containerEl.querySelector('#drawer');
  const board = document.querySelector('.board');
  if (_expanded) {
    drawer.classList.add('expanded');
    board?.classList.add('drawer-expanded');
    board?.classList.remove('drawer-open');
  } else {
    drawer.classList.remove('expanded');
    board?.classList.remove('drawer-expanded');
    board?.classList.add('drawer-open');
  }
}

export function switchTab(tabName) {
  _containerEl.querySelectorAll('.drawer-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tabName));
  _containerEl.querySelectorAll('.drawer-tab-content').forEach(c => c.classList.remove('active'));
  const id = tabName === 'logs' ? 'tabLogs' : tabName === 'artifacts' ? 'tabArtifacts' : 'tabConfig';
  _containerEl.querySelector(`#${id}`)?.classList.add('active');
}

function renderHeader(run) {
  const el = _containerEl.querySelector('#drawerHeader');
  const status = run.status || 'idle';
  el.innerHTML = `
    <div class="drawer-header-info">
      <div class="drawer-task-title">${escapeHtml(run.title)}</div>
      <div class="drawer-task-meta">
        <span class="status-badge ${status}">${status}</span>
        <span>${formatElapsed(run.started_at)}</span>
        <span>${repoShortName(run.repo_url)}</span>
      </div>
    </div>
    <div class="drawer-actions">
      <button id="btnExpand" title="Expandir">⇔</button>
      <button id="btnCloseDrawer" title="Fechar">✕</button>
    </div>
  `;
  el.querySelector('#btnExpand').addEventListener('click', toggleExpand);
  el.querySelector('#btnCloseDrawer').addEventListener('click', closeDrawer);
}

function renderProgress(steps) {
  const el = _containerEl.querySelector('#drawerProgress');
  const done = steps.filter(s => s.status === 'done' || s.status === 'skipped').length;
  const pct = steps.length ? Math.round((done / steps.length) * 100) : 0;
  el.innerHTML = `
    <div class="progress-bar-bg"><div class="progress-bar-fill" style="width:${pct}%"></div></div>
    <div class="progress-steps">
      ${steps.map(s => {
        let cls = '';
        if (s.status === 'done' || s.status === 'skipped') cls = 'done';
        else if (s.status === 'running') cls = 'active';
        else if (s.status === 'error') cls = 'error';
        else if (s.status === 'waiting') cls = 'waiting';
        return `<span class="progress-step ${cls}" data-step="${s.id || s.step_id}">${s.id || s.step_id}</span>`;
      }).join('')}
    </div>
  `;
}

function renderLogs(logs) {
  const el = _containerEl.querySelector('#tabLogs');
  el.innerHTML = logs.map(l => _logLineHtml(l)).join('');
  el.scrollTop = el.scrollHeight;
}

function appendLog(logLine) {
  const el = _containerEl.querySelector('#tabLogs');
  if (!el) return;
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 50;
  el.insertAdjacentHTML('beforeend', _logLineHtml(logLine));
  if (atBottom) el.scrollTop = el.scrollHeight;
}

function _logLineHtml(l) {
  const level = l.level || 'INFO';
  return `<div class="log-line">
    <span class="log-ts">${escapeHtml(l.ts || '')}</span>
    <span class="log-level ${level}">${level}</span>
    <span class="log-msg">${escapeHtml(l.msg || '')}</span>
  </div>`;
}

function renderArtifacts(files) {
  const el = _containerEl.querySelector('#tabArtifacts');
  if (!files || !files.length) {
    el.innerHTML = '<p style="color:var(--muted);font-size:13px">Nenhum artefato ainda.</p>';
    return;
  }
  el.innerHTML = files.map(f => {
    const ext = f.name?.split('.').pop() || 'md';
    return `<div class="artifact-item">
      <div class="artifact-icon ${ext}">${ext.toUpperCase()}</div>
      <span class="artifact-name">${escapeHtml(f.name)}</span>
    </div>`;
  }).join('');
}

function renderConfig(run) {
  const el = _containerEl.querySelector('#tabConfig');
  el.innerHTML = `
    <div class="config-card"><div class="config-label">Modelo</div><div class="config-value">${run.model || 'default'}</div></div>
    <div class="config-card"><div class="config-label">Repositório</div><div class="config-value">${repoShortName(run.repo_url)}</div></div>
    <div class="config-card"><div class="config-label">Branch</div><div class="config-value">${run.base_branch || 'main'}</div></div>
    <div class="config-card"><div class="config-label">Tokens</div><div class="config-value">${run.tokens || 0}</div></div>
  `;
}

function renderQuickActions(run) {
  const el = _containerEl.querySelector('#drawerActions');
  const status = run.status || 'idle';
  let html = `<button class="action-btn danger" data-action="stop">Parar</button>`;
  if (status === 'waiting') {
    html += `<button class="action-btn primary" data-action="approve">Aprovar</button>`;
    html += `<button class="action-btn secondary" data-action="reject">Rejeitar</button>`;
  }
  if (status === 'error') {
    html += `<button class="action-btn secondary" data-action="retry">Retry</button>`;
  }
  el.innerHTML = html;
  el.querySelectorAll('button').forEach(btn => {
    btn.addEventListener('click', () => _handleAction(btn.dataset.action));
  });
}

function _handleAction(action) {
  if (!_currentTaskId) return;
  if (action === 'stop' && _callbacks.onStop) _callbacks.onStop(_currentTaskId);
  if (action === 'approve' && _callbacks.onCheckpoint) _callbacks.onCheckpoint(_currentTaskId, 'approve', '');
  if (action === 'reject' && _callbacks.onCheckpoint) _callbacks.onCheckpoint(_currentTaskId, 'reject', '');
  if (action === 'retry' && _callbacks.onRetry) _callbacks.onRetry(_currentTaskId);
}

function onStepUpdate(stepData) {
  const stepEl = _containerEl.querySelector(`.progress-step[data-step="${stepData.id || stepData.step_id}"]`);
  if (stepEl) {
    stepEl.className = 'progress-step';
    const st = stepData.status;
    if (st === 'done' || st === 'skipped') stepEl.classList.add('done');
    else if (st === 'running') stepEl.classList.add('active');
    else if (st === 'error') stepEl.classList.add('error');
    else if (st === 'waiting') stepEl.classList.add('waiting');
  }
}

function onLogLine(data) {
  appendLog(data.line || data);
}

function onRunUpdate(runData) {
  renderHeader(runData);
  renderQuickActions(runData);
}

function onCheckpointEvent(data) {
  renderQuickActions({ status: 'waiting' });
}
