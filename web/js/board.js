import { formatElapsed, repoShortName, truncate } from './utils.js';
import { startRun } from './api.js';

const COLUMNS = [
  { id: 'col-backlog', title: 'Backlog', phase: 'backlog', color: 'var(--dim)' },
  { id: 'col-ambiente', title: 'Ambiente', phase: 'ambiente', color: 'var(--accent)' },
  { id: 'col-analise', title: 'Análise & Planej.', phase: 'analise', color: 'var(--purple)' },
  { id: 'col-aprovacao', title: 'Aprovação', phase: 'aprovacao', color: 'var(--yellow)' },
  { id: 'col-desenvolvimento', title: 'Desenvolvimento', phase: 'desenvolvimento', color: 'var(--accent)' },
  { id: 'col-validacao', title: 'Validação', phase: 'validacao', color: 'var(--yellow)' },
  { id: 'col-entrega', title: 'Entrega', phase: 'entrega', color: 'var(--accent2)' },
  { id: 'col-concluida', title: 'Concluída', phase: 'concluida', color: 'var(--accent2)' },
];

const PHASE_STEPS = {
  backlog: ['s1'],
  ambiente: ['s6', 's6b'],
  analise: ['s2', 's3', 's4'],
  aprovacao: ['s5'],
  desenvolvimento: ['s7'],
  validacao: ['s8', 's9', 's10'],
  entrega: ['s11', 's12'],
  concluida: ['s13'],
};

let _containers = {};
let _onCardClick = null;

export function initBoard(containerEl, onCardClick) {
  _onCardClick = onCardClick;
  containerEl.innerHTML = '';
  _containers = {};

  for (const col of COLUMNS) {
    const colEl = document.createElement('div');
    colEl.className = 'column';
    colEl.id = col.id;
    colEl.innerHTML = `
      <div class="col-header">
        <div class="col-dot" style="background:${col.color}"></div>
        <span class="col-title">${col.title}</span>
        <span class="col-count">0</span>
      </div>
      <div class="col-body"></div>
    `;
    containerEl.appendChild(colEl);
    _containers[col.phase] = colEl.querySelector('.col-body');
  }
}

export function renderBoard(runs) {
  for (const phase in _containers) {
    _containers[phase].innerHTML = '';
  }
  for (const run of runs) {
    const phase = run.phase || 'backlog';
    const container = _containers[phase];
    if (!container) continue;
    const card = renderCard(run);
    container.appendChild(card);
  }
  updateColumnCounts();
}

export function renderCard(run) {
  const el = document.createElement('div');
  el.className = 'card';
  el.dataset.taskId = run.task_id || run.id;
  _applyCardStatus(el, run);

  const phase = run.phase || 'backlog';
  const stepsInPhase = PHASE_STEPS[phase] || [];
  const steps = run.steps || [];

  el.innerHTML = `
    <div class="card-title">${truncate(run.title, 60)}</div>
    <div class="card-repo">${repoShortName(run.repo_url)}</div>
    <div class="card-substeps">${getSubStepDots(steps, stepsInPhase)}</div>
    <div class="card-substep-label">${getSubStepLabel(steps, stepsInPhase)}</div>
    ${(run.status === 'idle') ? '<button class="card-start-btn" data-start-task="' + (run.task_id || run.id) + '">Iniciar</button>' : ''}
    <div class="card-footer">
      <span class="card-time" data-started="${run.started_at || ''}">${formatElapsed(run.started_at)}</span>
      <span class="card-model">${run.model || 'default'}</span>
    </div>
  `;

  const startBtn = el.querySelector('[data-start-task]');
  if (startBtn) {
    startBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      startBtn.disabled = true;
      startBtn.textContent = 'Iniciando...';
      await startRun(startBtn.dataset.startTask);
    });
  }
  el.addEventListener('click', () => {
    if (_onCardClick) _onCardClick(el.dataset.taskId);
  });

  return el;
}

function _applyCardStatus(el, run) {
  el.classList.remove('idle', 'running', 'waiting', 'error', 'done');
  const status = run.status;
  if (status === 'running') el.classList.add('running');
  else if (status === 'waiting') el.classList.add('waiting');
  else if (status === 'error') el.classList.add('error');
  else if (status === 'done') el.classList.add('done');
  else if (status === 'idle') el.classList.add('idle');
}

export function updateCard(taskId, data) {
  const el = document.querySelector(`.card[data-task-id="${taskId}"]`);
  if (!el) return;
  if (data.status) _applyCardStatus(el, data);
  if (data.title) {
    const titleEl = el.querySelector('.card-title');
    if (titleEl) titleEl.textContent = truncate(data.title, 60);
  }
}

export function moveCard(taskId, fromPhase, toPhase) {
  const el = document.querySelector(`.card[data-task-id="${taskId}"]`);
  if (!el) return;
  const target = _containers[toPhase];
  if (!target) return;
  el.classList.add('card-entering');
  target.prepend(el);
  setTimeout(() => el.classList.remove('card-entering'), 300);
  updateColumnCounts();
}

export function removeCard(taskId) {
  const el = document.querySelector(`.card[data-task-id="${taskId}"]`);
  if (el) el.remove();
  updateColumnCounts();
}

export function updateColumnCounts() {
  for (const col of COLUMNS) {
    const container = _containers[col.phase];
    if (!container) continue;
    const colEl = document.getElementById(col.id);
    if (!colEl) continue;
    const count = container.children.length;
    colEl.querySelector('.col-count').textContent = String(count);
  }
}

export function updateNotifBadge(count) {
  const badge = document.getElementById('notifBadge');
  const countEl = document.getElementById('awaitingCount');
  if (!badge || !countEl) return;
  countEl.textContent = String(count);
  badge.style.display = count > 0 ? 'flex' : 'none';
}

export function highlightCard(taskId) {
  document.querySelectorAll('.card.active').forEach(c => c.classList.remove('active'));
  if (taskId) {
    const el = document.querySelector(`.card[data-task-id="${taskId}"]`);
    if (el) el.classList.add('active');
  }
}

function getSubStepDots(steps, stepsInPhase) {
  return stepsInPhase.map(sid => {
    const step = steps.find(s => (s.id || s.step_id) === sid);
    let cls = '';
    if (step) {
      const st = step.status;
      if (st === 'done' || st === 'skipped') cls = 'done';
      else if (st === 'running') cls = 'active';
      else if (st === 'error') cls = 'error';
    }
    return `<div class="card-substep-dot ${cls}"></div>`;
  }).join('');
}

function getSubStepLabel(steps, stepsInPhase) {
  for (const sid of stepsInPhase) {
    const step = steps.find(s => (s.id || s.step_id) === sid);
    if (step && step.status === 'running') {
      return `${step.title || sid} executando...`;
    }
    if (step && step.status === 'waiting') {
      return 'Aguardando aprovação';
    }
  }
  const allDone = stepsInPhase.every(sid => {
    const step = steps.find(s => (s.id || s.step_id) === sid);
    return step && (step.status === 'done' || step.status === 'skipped');
  });
  if (allDone && stepsInPhase.length > 0) return 'Concluída';
  return '';
}
