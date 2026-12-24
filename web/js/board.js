import { clickOnKeys, escapeHtml, formatElapsed, prLink, repoShortName, showToast, truncate } from './utils.js';
import { fetchRunDetail, startRun } from './api.js';
import { openEditForm } from './form.js';

const COLUMNS = [
  { id: 'col-backlog', title: 'Backlog', phase: 'backlog', color: 'var(--line)' },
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

const GITHUB_URL = /^https:\/\/github\.com\//;
const EXTERNAL_AUTHOR_WARNING = 'Aberta por alguém de fora do repositório. Leia antes de iniciar.';
const ISSUE_CHANGED_WARNING = 'Issue alterada no GitHub. Revise a tarefa antes de iniciar.';
const ISSUE_CLOSED_WARNING = 'Issue fechada no GitHub.';

let _containers = {};
let _onCardClick = null;

// Todas as runs conhecidas (chave: task_id). O DOM só recebe as que passam no filtro.
const _runs = new Map();
let _filterRepoId = null;   // null = aba "Todos"

function _key(run) {
  return run.task_id || run.id;
}

function _matches(run) {
  if (_filterRepoId === null) return true;
  return run.repo_id != null && String(run.repo_id) === String(_filterRepoId);
}

/** Mais recentes primeiro; runs ainda sem ``created_at`` (recém-chegadas) vão no topo. */
function _byNewest(a, b) {
  const ta = a.created_at ?? Number.POSITIVE_INFINITY;
  const tb = b.created_at ?? Number.POSITIVE_INFINITY;
  if (ta === tb) return 0;
  return tb > ta ? 1 : -1;
}

/** Link da issue só quando aponta para o GitHub (https); qualquer outra coisa vira ''. */
export function safeIssueUrl(url) {
  return typeof url === 'string' && GITHUB_URL.test(url) ? url : '';
}

/** Badge "Issue #N" (com link seguro) e as labels. Todo texto do GitHub passa por escapeHtml. */
export function issueBadgesHtml(issue) {
  if (!issue) return '';
  const number = Number(issue.number);
  const text = `Issue #${Number.isFinite(number) ? number : ''}`;
  const url = safeIssueUrl(issue.url);
  const badge = url
    ? `<a class="card-issue-badge" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(text)}</a>`
    : `<span class="card-issue-badge">${escapeHtml(text)}</span>`;
  const labels = (Array.isArray(issue.labels) ? issue.labels : [])
    .map(label => `<span class="card-label">${escapeHtml(String(label))}</span>`)
    .join('');
  return `<div class="card-issue">${badge}${labels}</div>`;
}

export function initBoard(containerEl, onCardClick) {
  _onCardClick = onCardClick;
  containerEl.innerHTML = '';
  _containers = {};
  clickOnKeys(containerEl, '.card');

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
      <p class="col-empty">Nenhuma tarefa</p>
    `;
    containerEl.appendChild(colEl);
    _containers[col.phase] = colEl.querySelector('.col-body');
  }
}

/** Substitui as runs conhecidas pelas recebidas e redesenha o quadro com o filtro atual. */
export function renderBoard(runs) {
  _runs.clear();
  for (const run of runs) _runs.set(_key(run), run);
  _renderAll();
}

/** Acrescenta ou atualiza runs (ex.: as de um repositório) sem descartar as demais. */
export function mergeRuns(runs) {
  for (const run of runs) {
    const key = _key(run);
    _runs.set(key, { ..._runs.get(key), ...run });
  }
  _renderAll();
}

/** Mostra só as runs do repositório (``null`` = todas, inclusive as sem vínculo). */
export function setBoardFilter(repoId) {
  _filterRepoId = repoId === null || repoId === undefined || repoId === '' ? null : Number(repoId);
  _renderAll();
}

function _renderAll() {
  for (const phase in _containers) {
    _containers[phase].innerHTML = '';
  }
  const visible = [..._runs.values()].filter(_matches).sort(_byNewest);
  for (const run of visible) {
    const container = _containers[run.phase || 'backlog'];
    if (!container) continue;
    container.appendChild(renderCard(run));
  }
  updateColumnCounts();
}

function _cardAction(run, incomplete) {
  if (run.status !== 'idle' || run.queued) return '';
  return incomplete
    ? '<button class="card-start-btn card-complete-btn">Completar dados</button>'
    : '<button class="card-start-btn">Iniciar</button>';
}

function renderCard(run) {
  const taskId = run.task_id || run.id;
  const finished = run.status === 'done' || run.status === 'error';
  const incomplete = run.status === 'idle' && Boolean(run.needs_completion);
  const label = cardLabel(run);
  const el = document.createElement('div');
  el.className = `card ${run.status}${incomplete ? ' incomplete' : ''}`;
  el.dataset.taskId = taskId;
  el.dataset.repoId = run.repo_id ?? '';
  el.tabIndex = 0;
  el.setAttribute('role', 'group');
  el.setAttribute('aria-label', `Tarefa: ${run.title}`);
  el.innerHTML = `
    ${issueBadgesHtml(run.issue)}
    <div class="card-title">${escapeHtml(truncate(run.title, 60))}</div>
    <div class="card-repo">${escapeHtml(repoShortName(run.repo_url))}</div>
    <div class="card-substeps">${subStepDots(run)}</div>
    <div class="card-substep-label ${label.cls || ''}">${escapeHtml(label.text)}</div>
    ${run.issue && !run.issue.trusted ? `<div class="card-issue-warning">${EXTERNAL_AUTHOR_WARNING}</div>` : ''}
    ${run.issue?.changed ? `<div class="card-issue-warning">${ISSUE_CHANGED_WARNING}</div>` : ''}
    ${run.issue?.closed ? `<div class="card-issue-warning">${ISSUE_CLOSED_WARNING}</div>` : ''}
    ${_cardAction(run, incomplete)}
    ${prLink(run.pr_url, 'card-pr')}
    <div class="card-footer">
      <span class="card-time" data-started="${run.started_at || ''}">${run.started_at ? formatElapsed(run.started_at, finished ? run.ended_at : null) : ''}</span>
      <span class="card-model">${escapeHtml(run.model || 'default')}</span>
    </div>
  `;

  const startBtn = el.querySelector('.card-start-btn:not(.card-complete-btn)');
  startBtn?.addEventListener('click', async (e) => {
    e.stopPropagation();
    startBtn.disabled = true;
    startBtn.textContent = 'Iniciando...';
    try {
      await startRun(taskId);
    } catch (err) {
      showToast(err.message);
      startBtn.disabled = false;
      startBtn.textContent = 'Iniciar';
    }
  });
  const completeBtn = el.querySelector('.card-complete-btn');
  completeBtn?.addEventListener('click', (e) => {
    e.stopPropagation();
    _openCompletion(taskId, completeBtn);
  });
  el.querySelector('.card-pr')?.addEventListener('click', (e) => e.stopPropagation());
  el.querySelector('a.card-issue-badge')?.addEventListener('click', (e) => e.stopPropagation());
  el.addEventListener('click', () => _onCardClick(taskId));
  return el;
}

/** Abre o formulário em modo "Completar tarefa" com os dados atuais da run. */
async function _openCompletion(taskId, button) {
  button.disabled = true;
  try {
    const detail = await fetchRunDetail(taskId);
    const input = detail.outputs?.['task_input.json'] || detail.task_input;
    if (!input) {
      showToast('Não foi possível carregar os dados desta tarefa');
      return;
    }
    openEditForm(taskId, input, () => showToast('Dados salvos. A tarefa já pode ser iniciada.'));
  } catch (err) {
    showToast(err.message);
  } finally {
    button.disabled = false;
  }
}

function findCard(taskId) {
  return document.querySelector(`.card[data-task-id="${taskId}"]`);
}

/** Primeira run conhecida (visível ou não) que atende o predicado, ou ``null``. */
export function findRun(predicate) {
  for (const run of _runs.values()) {
    if (predicate(run)) return run;
  }
  return null;
}

/** Se o card da tarefa está no quadro (passou no filtro da aba atual). */
export function isCardVisible(taskId) {
  return Boolean(findCard(taskId));
}

/** Redesenha o card e o coloca na raia da fase atual; fora do filtro, o card sai do quadro. */
export function upsertCard(run) {
  const taskId = _key(run);
  const previous = _runs.get(taskId);
  const merged = {
    ...previous,
    ...run,
    created_at: previous?.created_at ?? run.created_at ?? Date.now() / 1000,
  };
  _runs.set(taskId, merged);

  const current = findCard(taskId);
  if (!_matches(merged)) {
    // Ex.: o repositório da tarefa mudou numa edição; ela deixa a aba atual.
    if (current) current.remove();
    updateColumnCounts();
    return;
  }

  const target = _containers[merged.phase || 'backlog'];
  if (!target) return;
  const focused = current?.contains(document.activeElement);
  const card = renderCard(merged);
  if (current && current.parentElement === target) {
    current.replaceWith(card);
  } else {
    if (current) current.remove();
    card.classList.add('card-entering');
    target.prepend(card);
  }
  if (focused) card.focus({ preventScroll: true });
  updateColumnCounts();
}

export function removeCard(taskId) {
  _runs.delete(taskId);
  findCard(taskId)?.remove();
  updateColumnCounts();
}

export function updateColumnCounts() {
  for (const col of COLUMNS) {
    const container = _containers[col.phase];
    if (!container) continue;
    const colEl = document.getElementById(col.id);
    if (!colEl) continue;
    const count = container.querySelectorAll('.card').length;
    colEl.querySelector('.col-count').textContent = String(count);
    const empty = colEl.querySelector('.col-empty');
    if (empty) empty.hidden = count > 0;
  }
}

export function updateNotifBadge(count) {
  const badge = document.getElementById('notifBadge');
  const countEl = document.getElementById('awaitingCount');
  if (!badge || !countEl) return;
  countEl.textContent = String(count);
  badge.style.display = count > 0 ? 'flex' : 'none';
}

const DOT_CLASS = { done: 'done', skipped: 'done', running: 'active', waiting: 'active', error: 'error' };

function subStepDots(run) {
  return (PHASE_STEPS[run.phase] || []).map(id => {
    // Runs concluídas vêm do banco sem a lista de etapas.
    const status = run.status === 'done' ? 'done' : (run.steps || []).find(s => s.id === id)?.status;
    return `<div class="card-substep-dot ${DOT_CLASS[status] || ''}"></div>`;
  }).join('');
}

/** O que está acontecendo com a tarefa; ``cls`` destaca o que depende do usuário. */
function cardLabel(run) {
  if (run.queued) return { text: 'Na fila, aguardando vaga' };
  if (run.status === 'idle' && run.needs_completion && !run.queued) return { text: 'Falta completar os dados', cls: 'attention' };
  if (run.status === 'done') return run.issue_closed ? { text: 'Concluída, issue fechada', cls: 'ok' } : { text: 'Concluída' };
  if (run.status === 'error') return { text: run.failed_step ? `Erro em: ${run.failed_step}` : 'Erro', cls: 'error' };
  if (run.status === 'waiting') return { text: 'Aguardando sua aprovação', cls: 'attention' };
  if (run.awaiting_review) return { text: 'Aguardando você no GitHub', cls: 'attention' };
  const current = (run.steps || []).find(s => s.status === 'running');
  return { text: current ? `${current.title}...` : '' };
}
