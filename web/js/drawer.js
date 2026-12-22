import * as api from './api.js';
import { connectRunSSE, disconnectRunSSE } from './sse.js';
import { formatElapsed, formatTime, escapeHtml, repoShortName } from './utils.js';

let _containerEl = null;
let _callbacks = {};
let _currentTaskId = null;
let _expanded = false;
let _openSteps = new Set();
let _runData = null;


function _sanitizeLogHtml(html) {
  if (!html) return '';
  const tmp = document.createElement('div');
  tmp.textContent = html;
  let safe = tmp.innerHTML;
  safe = safe.replace(/&lt;span class=&quot;(file|hi|ok|err)&quot;&gt;/g, '<span class="log-$1">');
  safe = safe.replace(/&lt;\/span&gt;/g, '</span>');
  return safe;
}

const STATUS_ICON = { pending: '\u2015', running: '\u25CF', waiting: '\u23F8', done: '\u2713', error: '\u2715', skipped: '\u2014' };

const KANBAN_PHASES = [
  { id: 'backlog', title: 'Backlog', steps: ['s1'] },
  { id: 'ambiente', title: 'Ambiente', steps: ['s6', 's6b'] },
  { id: 'analise', title: 'An\u00e1lise', steps: ['s2', 's3', 's4'] },
  { id: 'aprovacao', title: 'Aprova\u00e7\u00e3o', steps: ['s5'] },
  { id: 'desenvolvimento', title: 'Desenvolvimento', steps: ['s7'] },
  { id: 'validacao', title: 'Valida\u00e7\u00e3o', steps: ['s8', 's9', 's10'] },
  { id: 'entrega', title: 'Entrega', steps: ['s11', 's12'] },
  { id: 'concluida', title: 'Conclu\u00edda', steps: ['s13'] },
];

export function initDrawer(containerEl, callbacks) {
  _containerEl = containerEl;
  _callbacks = callbacks;
  containerEl.innerHTML = `
    <div class="drawer-overlay" id="drawerOverlay"></div>
    <div class="drawer" id="drawer">
      <div class="drawer-header" id="drawerHeader"></div>
      <div class="drawer-stats" id="drawerStats"></div>
      <div class="drawer-steps" id="drawerSteps"></div>
      <div class="drawer-diff" id="drawerDiff"></div>
      <div class="drawer-artifacts" id="drawerArtifacts"></div>
      <div class="drawer-quick-actions" id="drawerActions"></div>
    </div>
  `;
  containerEl.querySelector('#drawerOverlay').addEventListener('click', () => closeDrawer());
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && _currentTaskId) closeDrawer();
  });
}

export async function openDrawer(taskId) {
  _currentTaskId = taskId;
  _expanded = false;
  _openSteps = new Set();

  const drawer = _containerEl.querySelector('#drawer');
  const overlay = _containerEl.querySelector('#drawerOverlay');
  drawer.classList.remove('expanded');
  drawer.classList.add('open');
  overlay.classList.add('open');
  document.querySelector('.board')?.classList.add('drawer-open');

  try {
    const run = await api.fetchRunDetail(taskId);
    _runData = run;
    _openSteps = new Set();
    if (run.steps) {
      for (const s of run.steps) {
        if (s.status === 'running' || s.status === 'waiting' || s.status === 'error') {
          _openSteps.add(s.id || s.step_id);
        }
      }
    }
    renderHeader(run);
    renderStats(run);
    renderSteps(run);
    renderQuickActions(run);
    renderArtifacts(taskId);

    renderDiff(run);

    connectRunSSE(taskId, {
      onStep: onStepUpdate,
      onLog: onLogLine,
      onRun: onRunUpdate,
      onCheckpoint: onCheckpointEvent,
      onContext: (data) => renderArtifacts(_currentTaskId),
      onDiff: (diff) => _updateDiff(diff),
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
  _runData = null;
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
      <button id="btnExpand" title="Expandir">\u21D4</button>
      <button id="btnCloseDrawer" title="Fechar">\u2715</button>
    </div>
  `;
  el.querySelector('#btnExpand').addEventListener('click', toggleExpand);
  el.querySelector('#btnCloseDrawer').addEventListener('click', closeDrawer);
}

function renderStats(run) {
  const el = _containerEl.querySelector('#drawerStats');
  const steps = run.steps || [];
  const done = steps.filter(s => s.status === 'done' || s.status === 'skipped').length;
  const running = steps.filter(s => s.status === 'running').length;
  const remaining = steps.length - done - running;
  el.innerHTML = `
    <div class="drawer-stat"><div class="drawer-stat-val">${done}</div><div class="drawer-stat-lbl">conclu\u00eddas</div></div>
    <div class="drawer-stat"><div class="drawer-stat-val">${running}</div><div class="drawer-stat-lbl">ativa</div></div>
    <div class="drawer-stat"><div class="drawer-stat-val">${remaining}</div><div class="drawer-stat-lbl">restantes</div></div>
    <div class="drawer-stat"><div class="drawer-stat-val">${_formatTokens(run.tokens || 0)}</div><div class="drawer-stat-lbl">tokens</div></div>
  `;
}

function _formatTokens(n) {
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
  return String(n);
}

function renderSteps(run) {
  const el = _containerEl.querySelector('#drawerSteps');
  const steps = run.steps || [];
  const logs = {};
  if (run.logs) {
    for (const l of run.logs) {
      const sid = l.step_id || l.stepId;
      if (sid) { (logs[sid] = logs[sid] || []).push(l); }
    }
  }
  for (const s of steps) {
    if (s.logs && s.logs.length) logs[s.id || s.step_id] = s.logs;
  }

  let html = '';
  for (const phase of KANBAN_PHASES) {
    const phaseSteps = steps.filter(s => phase.steps.includes(s.id || s.step_id));
    if (!phaseSteps.length) continue;
    const pStatus = _phaseStatus(phaseSteps);
    const pLabel = pStatus === 'done' ? 'conclu\u00eddo' : pStatus === 'running' ? 'em andamento' : pStatus === 'error' ? 'erro' : 'aguardando';

    html += `<div class="phase-row">
      <div class="phase-dot ${pStatus}"></div>
      <div class="phase-name">${phase.title}</div>
      <div class="phase-line"></div>
      <div class="phase-status">${pLabel}</div>
    </div>`;

    for (const step of phaseSteps) {
      const sid = step.id || step.step_id;
      const st = step.status || 'pending';
      const isOpen = _openSteps.has(sid);
      const stepLogs = logs[sid] || [];
      const hasBody = stepLogs.length > 0 || (step.extra && step.extra.checkpoint);
      const time = _stepTime(step);
      const typeCls = step.type === 'agent' ? 'agent' : step.type === 'ui' ? 'ui' : 'process';
      const typeLabel = step.type === 'agent' ? 'Agente' : step.type === 'ui' ? 'UI' : 'Processo';
      const isActive = st === 'running';

      let flag = '';
      if (step.extra && step.extra.retry_badge) flag = `<span class="attempt-badge">RETRY #${step.extra.retry_badge}</span>`;
      if (step.extra && step.extra.fail_badge) flag = `<span class="flag-fail">FALHA</span>`;
      if (st === 'running' && step.attempt > 1) flag = `<span class="attempt-badge">attempt ${step.attempt}</span>`;

      let icon = STATUS_ICON[st] || '';
      if (st === 'running') icon = '<span class="step-spinner">\u21BB</span>';

      html += `<div class="step-card ${isActive ? 'active' : ''}" data-step-id="${sid}">
        <div class="step-card-head" data-step="${sid}">
          <div class="step-icon ${st}">${icon}</div>
          <div class="step-card-info">
            <div class="step-card-title ${st === 'pending' ? 'pending' : ''}">${escapeHtml(step.title)}</div>
            <div class="step-card-sub">${escapeHtml(step.desc || '')}</div>
          </div>
          <div class="step-card-right">
            ${flag}
            <span class="type-badge ${typeCls}">${typeLabel}</span>
            <span class="step-time">${time}</span>
            ${hasBody ? `<span class="step-chevron ${isOpen ? 'open' : ''}">\u25B6</span>` : '<span style="width:16px"></span>'}
          </div>
        </div>
        <div class="step-card-body ${isOpen ? 'open' : ''}" id="body-${sid}">${_renderBody(step, stepLogs)}</div>
      </div>`;
    }
  }
  html += `<details class="all-logs-toggle"><summary class="all-logs-header">Ver todos os logs</summary><div class="all-logs-body" id="allLogsBody"></div></details>`;
  el.innerHTML = html;
  _attachStepListeners();
  const allLogsBody = el.querySelector('#allLogsBody');
  if (allLogsBody) {
    let allLogs = [];
    for (const s of steps) {
      const sid = s.id || s.step_id;
      const sLogs = logs[sid] || s.logs || [];
      for (const l of sLogs) allLogs.push({ ...l, _step: sid, _title: s.title });
    }
    allLogsBody.innerHTML = allLogs.map(l => {
      const level = l.level || 'INFO';
      return `<div class="log-line"><span class="log-ts">${escapeHtml(l.ts || '')}</span><span class="log-level ${level}">${level}</span><span class="log-step-tag">${escapeHtml(l._title)}</span><span class="log-msg">${_sanitizeLogHtml(l.msg || '')}</span></div>`;
    }).join('');
  }
}

function _phaseStatus(steps) {
  if (steps.some(s => s.status === 'error')) return 'error';
  if (steps.some(s => s.status === 'running' || s.status === 'waiting')) return 'running';
  const settled = steps.filter(s => s.status === 'done' || s.status === 'skipped');
  if (settled.length === steps.length && steps.some(s => s.status === 'done')) return 'done';
  return 'pending';
}

function _stepTime(step) {
  if (!step.started_at) return '-';
  const end = step.ended_at || (Date.now() / 1000);
  const s = Math.round(end - step.started_at);
  return String(Math.floor(s / 60)) + ':' + String(s % 60).padStart(2, '0');
}

function _renderBody(step, logs) {
  let html = '';
  if (step.extra && step.extra.checkpoint) {
    html += _renderLogs(logs);
    html += `<div class="cp-inline">
      <span>\u23F8 Plano aguardando sua aprova\u00e7\u00e3o</span>
      <button type="button" data-cp-reopen="${step.id || step.step_id}">Abrir</button>
    </div>`;
    return html;
  }
  html += _renderLogs(logs);
  if (step.extra && step.extra.retry_banner) {
    const b = step.extra.retry_banner;
    const gaps = (b.gaps || []).map(g => `<li>${escapeHtml(g)}</li>`).join('');
    html += `<div class="retry-banner"><strong>Tentativa ${b.attempt} de ${b.max}</strong><ul>${gaps}</ul></div>`;
  }
  return html;
}

function _renderLogs(logs) {
  if (!logs.length) return '';
  return logs.map(l => {
    const level = l.level || 'INFO';
    return `<div class="log-line">
      <span class="log-ts">${escapeHtml(l.ts || '')}</span>
      <span class="log-level ${level}">${level}</span>
      <span class="log-msg">${_sanitizeLogHtml(l.msg || '')}</span>
    </div>`;
  }).join('');
}

function _attachStepListeners() {
  const el = _containerEl.querySelector('#drawerSteps');
  el.querySelectorAll('.step-card-head').forEach(h => {
    h.addEventListener('click', (e) => {
      if (e.target.closest('button')) return;
      const sid = h.getAttribute('data-step');
      if (_openSteps.has(sid)) _openSteps.delete(sid);
      else _openSteps.add(sid);
      if (_runData) renderSteps(_runData);
    });
  });
  el.querySelectorAll('[data-cp-reopen]').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
    });
  });
}

function renderQuickActions(run) {
  const el = _containerEl.querySelector('#drawerActions');
  const status = run.status || 'idle';
  let html = '';
  if (status === 'idle') {
    html += `<button class="action-btn primary" data-action="start">Iniciar execu\u00e7\u00e3o</button>`;
  } else {
    html += `<button class="action-btn danger" data-action="stop">Parar</button>`;
  }
  if (status === 'waiting') {
    html += `<button class="action-btn primary" data-action="approve">Aprovar</button>`;
    html += `<button class="action-btn secondary" data-action="reject">Rejeitar</button>`;
  }
  if (status === 'error') {
    html += `<button class="action-btn primary" data-action="retry">Retry</button>`;
  }
  el.innerHTML = html;
  el.querySelectorAll('button').forEach(btn => {
    btn.addEventListener('click', () => _handleAction(btn.dataset.action));
  });
}

function renderDiff(run) {
  const el = _containerEl.querySelector('#drawerDiff');
  if (!el) return;
  const diff = (run.outputs && run.outputs._diff) || '';
  if (!diff) { el.innerHTML = ''; return; }
  el.innerHTML = `<details class="diff-section" open>
    <summary class="diff-header">Diff das alterações</summary>
    <pre class="diff-content">${_colorDiff(diff)}</pre>
  </details>`;
}

function _updateDiff(diffText) {
  const el = _containerEl.querySelector('#drawerDiff');
  if (!el) return;
  if (_runData) { if (!_runData.outputs) _runData.outputs = {}; _runData.outputs._diff = diffText; }
  el.innerHTML = `<details class="diff-section" open>
    <summary class="diff-header">Diff das alterações</summary>
    <pre class="diff-content">${_colorDiff(diffText)}</pre>
  </details>`;
}

function _colorDiff(text) {
  return escapeHtml(text).split('\n').map(line => {
    if (line.startsWith('+') && !line.startsWith('+++')) return `<span class="diff-add">${line}</span>`;
    if (line.startsWith('-') && !line.startsWith('---')) return `<span class="diff-del">${line}</span>`;
    if (line.startsWith('@@')) return `<span class="diff-hunk">${line}</span>`;
    return line;
  }).join('\n');
}

async function renderArtifacts(taskId) {
  const el = _containerEl.querySelector('#drawerArtifacts');
  if (!el) return;
  try {
    const files = await api.fetchContextFiles(taskId);
    if (!files || !files.length) {
      el.innerHTML = '';
      return;
    }
    let html = '<div class="artifacts-header">Artefatos gerados</div>';
    for (const f of files) {
      const name = f.name || 'arquivo';
      const isJson = name.endsWith('.json');
      let content = f.content || '';
      if (isJson) {
        try { content = JSON.stringify(JSON.parse(content), null, 2); } catch(e) {}
      }
      html += `<details class="artifact-item">
        <summary class="artifact-name">${escapeHtml(name)}</summary>
        <pre class="artifact-content">${escapeHtml(content)}</pre>
      </details>`;
    }
    el.innerHTML = html;
  } catch (e) {
    el.innerHTML = '';
  }
}

function _handleAction(action) {
  if (!_currentTaskId) return;
  const container = document.querySelector('.drawer-quick-actions');
  if (container) container.querySelectorAll('button').forEach(b => { b.disabled = true; b.style.opacity = '0.5'; });
  if (action === 'start' && _callbacks.onStart) _callbacks.onStart(_currentTaskId);
  if (action === 'stop' && _callbacks.onStop) {
    if (container) container.innerHTML = '<span style="color:var(--warn);font-size:13px;">Parando...</span>';
    _callbacks.onStop(_currentTaskId);
  }
  if (action === 'approve' && _callbacks.onCheckpoint) _callbacks.onCheckpoint(_currentTaskId, 'approve', '');
  if (action === 'reject' && _callbacks.onCheckpoint) _callbacks.onCheckpoint(_currentTaskId, 'reject', '');
  if (action === 'retry' && _callbacks.onRetry) _callbacks.onRetry(_currentTaskId);
}

function onStepUpdate(stepData) {
  if (!_runData) return;
  const sid = stepData.id || stepData.step_id;
  const idx = _runData.steps.findIndex(s => (s.id || s.step_id) === sid);
  if (idx >= 0) {
    _runData.steps[idx] = { ..._runData.steps[idx], ...stepData };
  } else {
    _runData.steps.push(stepData);
  }
  if (stepData.status === 'running' || stepData.status === 'waiting' || stepData.status === 'error') {
    _openSteps.add(sid);
  }
  renderStats(_runData);
  renderSteps(_runData);
}

function onLogLine(data) {
  if (!_runData) return;
  const line = data.line || data;
  const sid = data.step_id || line.step_id;
  if (!sid) return;
  const step = _runData.steps.find(s => (s.id || s.step_id) === sid);
  if (step) {
    if (!step.logs) step.logs = [];
    step.logs.push(line);
  }
  const bodyEl = _containerEl.querySelector(`#body-${sid}`);
  if (bodyEl && bodyEl.classList.contains('open')) {
    const atBottom = bodyEl.scrollHeight - bodyEl.scrollTop - bodyEl.clientHeight < 50;
    const level = line.level || 'INFO';
    bodyEl.insertAdjacentHTML('beforeend',
      `<div class="log-line"><span class="log-ts">${escapeHtml(line.ts || '')}</span><span class="log-level ${level}">${level}</span><span class="log-msg">${_sanitizeLogHtml(line.msg || '')}</span></div>`
    );
    if (atBottom) bodyEl.scrollTop = bodyEl.scrollHeight;
  }
}

function onRunUpdate(runData) {
  if (!_runData) return;
  Object.assign(_runData, runData);
  renderHeader(_runData);
  renderStats(_runData);
  renderQuickActions(_runData);
}

function onCheckpointEvent(data) {
  renderQuickActions({ status: 'waiting' });
}
