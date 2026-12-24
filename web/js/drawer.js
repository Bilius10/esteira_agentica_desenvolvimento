import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { connectRunSSE, disconnectRunSSE } from './sse.js';
import { clickOnKeys, formatElapsed, escapeHtml, repoShortName, prLink, showToast } from './utils.js';
import { initPlanModal, openPlanModal, closePlanModal, clearPlanDraft } from './plan-modal.js';
import { confirmAction } from './confirm-modal.js';
import { openEditForm } from './form.js';
import { issueBadgesHtml } from './board.js';

const RECONNECT_MS = 3000;

const STATUS_ICON = { pending: '\u2015', waiting: '\u23F8', done: '\u2713', error: '\u2715', skipped: '\u2014' };
const STATUS_LABEL = { idle: 'não iniciada', running: 'em execução', waiting: 'aguardando aprovação', done: 'concluída', error: 'erro' };
const TYPE_LABEL = { agent: 'Agente', ui: 'UI', process: 'Processo' };

/* Estado do agente na linha ao vivo do card (step.extra.agent_live). Na fase "gerando", o
   servidor manda o rótulo do agente em generating_label ('gerando o código' no Coder). */
const LIVE_STATE = { reading: 'lendo o projeto', generating: 'gerando a resposta' };
const IDLE_STATE = 'sem atividade';

/* Acima disso (sem contar as tags de realce), ou com quebra de linha, o log aparece resumido. */
const LONG_LOG_CHARS = 160;

const KANBAN_PHASES = [
  { title: 'Backlog', steps: ['s1'] },
  { title: 'Ambiente', steps: ['s6', 's6b'] },
  { title: 'Análise & Planejamento', steps: ['s2', 's3', 's4'] },
  { title: 'Aprovação', steps: ['s5'] },
  { title: 'Desenvolvimento', steps: ['s7'] },
  { title: 'Validação', steps: ['s8', 's9', 's10'] },
  { title: 'Entrega', steps: ['s11', 's12'] },
  { title: 'Concluída', steps: ['s13'] },
];

let _root = null;
let _taskId = null;
let _run = null;
let _tab = 'steps';
let _logFilter = '';
let _openSteps = new Set();
/* Linhas longas expandidas, por chave `${step.id}:${índice}` (os logs só crescem; o reset os limpa). */
let _expandedLogs = new Set();

const $ = (sel) => _root.querySelector(sel);

export function initDrawer(containerEl) {
  _root = containerEl;
  containerEl.innerHTML = `
    <div class="detail" id="detail">
      <div class="detail-header">
        <div class="detail-info" id="detailInfo"></div>
        <div class="detail-actions" id="detailActions"></div>
        <button class="detail-close" id="btnCloseDetail" title="Fechar (Esc)">\u2715</button>
      </div>
      <div class="detail-tabs">
        <button class="detail-tab" data-tab="steps">Etapas</button>
        <button class="detail-tab" data-tab="logs">Logs</button>
        <button class="detail-tab" data-tab="diff">Diff <span class="tab-count" id="diffCount"></span></button>
      </div>
      <div class="detail-pane" data-pane="steps">
        <div class="detail-stats" id="detailStats"></div>
        <div class="detail-grid">
          <div id="detailSteps"></div>
          <div class="detail-artifacts" id="detailArtifacts"></div>
        </div>
      </div>
      <div class="detail-pane" data-pane="logs">
        <div class="logs-toolbar">
          <select id="logFilter" aria-label="Etapa"></select>
          <span id="logTotal"></span>
        </div>
        <div class="logs-view" id="logsView"></div>
      </div>
      <div class="detail-pane" data-pane="diff" id="diffView"></div>
    </div>
  `;

  $('#btnCloseDetail').addEventListener('click', closeDrawer);
  $('#logFilter').addEventListener('change', (e) => { _logFilter = e.target.value; renderLogs(); });
  _root.querySelectorAll('.detail-tab').forEach(btn => {
    btn.addEventListener('click', () => showTab(btn.dataset.tab));
  });
  $('#detailSteps').addEventListener('click', onStepsClick);
  clickOnKeys($('#detailSteps'), '.step-card-head');
  $('#logsView').addEventListener('click', onLogsClick);
  $('#detailActions').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-action]');
    if (btn) runAction(btn.dataset.action);
  });

  initPlanModal((decision, feedback) => runAction(decision, feedback));

  setInterval(tick, 1000);
}

export async function openDrawer(taskId) {
  _taskId = taskId;
  _run = null;
  _openSteps = new Set();
  _expandedLogs = new Set();
  _logFilter = '';
  $('#detail').classList.add('open');
  document.body.classList.add('detail-open');
  overlayOpened(hideDrawer);
  showTab('steps');
  _root.querySelectorAll('.detail-pane').forEach(p => { p.scrollTop = 0; });
  await refreshDrawer();
}

export function closeDrawer() {
  dismissOverlay(hideDrawer);
}

function hideDrawer() {
  disconnectRunSSE();
  $('#detail').classList.remove('open');
  document.body.classList.remove('detail-open');
  _taskId = null;
  _run = null;
}

/** A tarefa foi excluída: fecha o detalhe se for ela que está aberta. */
export function runDeleted(taskId) {
  if (taskId === _taskId) closeDrawer();
}

/** Recarrega a run e reconecta os eventos (também usado após um retry ou queda da conexão). */
async function refreshDrawer() {
  const taskId = _taskId;
  if (!taskId) return;
  let run;
  try {
    run = await api.fetchRunDetail(taskId);
  } catch (e) {
    if (taskId !== _taskId) return;
    if (_run && e.status !== 404) {   // servidor fora do ar: mantém a tela e tenta de novo
      reconnectLater(taskId);
      return;
    }
    showToast(`Não foi possível abrir a tarefa: ${e.message}`);
    closeDrawer();
    return;
  }
  if (taskId !== _taskId) return;
  _run = normalizeRun(run);
  renderHeader();
  renderActions();
  renderStats();
  renderSteps();
  renderArtifacts();
  renderDiff();
  renderLogs();

  // Uma run concluída lida do banco não tem eventos para acompanhar.
  if (run.last_event_id === undefined) return;
  connectRunSSE(taskId, run.last_event_id, {
    step: (e) => onStepUpdate(e.step),
    log: onLogLine,
    run: (e) => onRunUpdate(e.run),
    context: renderArtifacts,
    diff: (e) => { _run.outputs._diff = e.diff; renderDiff(); },
  }, () => reconnectLater(taskId));
}

function reconnectLater(taskId) {
  setTimeout(() => { if (taskId === _taskId) refreshDrawer(); }, RECONNECT_MS);
}

/** Runs lidas do banco trazem ``step_id`` e uma lista única de logs; em memória, ``id`` e logs por etapa. */
function normalizeRun(run) {
  const steps = (run.steps || []).map(s => {
    const id = s.step_id || s.id;
    const logs = s.logs || (run.logs || []).filter(l => l.step_id === id);
    return { ...s, id, logs, extra: s.extra || {} };
  });
  return { ...run, steps, outputs: run.outputs || {} };
}

function showTab(tab) {
  _tab = tab;
  _root.querySelectorAll('.detail-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  _root.querySelectorAll('.detail-pane').forEach(p => p.classList.toggle('active', p.dataset.pane === tab));
  if (tab === 'logs') renderLogs();
}

/* ── Issue de origem ── */
/** Issue do GitHub de onde a tarefa veio (ou ``null``). */
function runIssue() {
  return _run.issue ?? _run.task_input?.issue ?? _run.outputs['task_input.json']?.issue ?? null;
}

/** Tarefa importada de uma issue que ainda precisa ter os dados completados. */
function runIncomplete() {
  return Boolean(_run.needs_completion ?? _run.outputs['task_input.json']?.needs_completion);
}

/** Issue de origem fechada depois do merge (só quando confirmado) ou o aviso de falha. */
function issueCloseHtml() {
  const info = _run.outputs['issue_close.json'] || {};
  const closed = _run.issue_closed ?? Boolean(info.closed || info.already_closed);
  const error = _run.issue_close_error ?? info.error ?? '';
  if (closed) return '<span class="issue-close-status ok">Issue fechada no GitHub</span>';
  if (error) {
    return `<span class="issue-close-status warn" role="status">Não foi possível fechar a issue: ${escapeHtml(String(error))}</span>`;
  }
  return '';
}

/* ── Cabeçalho e ações ── */
function runStatus() {
  if (_run.queued) return ['idle', 'na fila, aguardando vaga'];
  if (_run.awaiting_review) return ['waiting', 'aguardando você no GitHub'];
  if (_run.status === 'error' && _run.failed_step) return ['error', `erro em: ${_run.failed_step}`];
  return [_run.status, STATUS_LABEL[_run.status]];
}

function renderHeader() {
  const [cls, label] = runStatus();
  $('#detailInfo').innerHTML = `
    <div class="detail-title">${escapeHtml(_run.title)}</div>
    <div class="detail-meta">
      <span class="status-badge ${cls}">${escapeHtml(label)}</span>
      <span id="detailElapsed">${runElapsed()}</span>
      <span>${escapeHtml(repoShortName(_run.repo_url))}</span>
      ${issueBadgesHtml(runIssue())}
      ${issueCloseHtml()}
    </div>`;
}

function runElapsed() {
  if (!_run.started_at) return '';
  const finished = _run.status === 'done' || _run.status === 'error';
  return formatElapsed(_run.started_at, finished ? _run.ended_at : null);
}

function renderActions() {
  const { status, queued } = _run;
  const button = (action, cls, label) => `<button class="action-btn ${cls}" data-action="${action}">${label}</button>`;
  let html = prLink(_run.pr_url || (_run.outputs['pr_result.json'] || {}).pr_url, 'action-btn pr');
  if (status === 'idle' && !queued) {
    html += runIncomplete()
      ? button('complete', 'primary', 'Completar dados')
      : button('start', 'primary', 'Iniciar execução');
    html += button('edit', 'secondary', 'Editar');
  }
  if (status === 'waiting') {
    html += button('plan', 'secondary', 'Ver plano');
    html += button('approve', 'primary', 'Aprovar');
  }
  if (status === 'error' && !queued) html += button('retry', 'primary', 'Tentar de novo');
  if (status === 'running' || status === 'waiting') html += button('stop', 'danger', 'Parar');
  else if (queued) html += button('stop', 'danger', 'Sair da fila');
  else html += button('delete', 'danger', 'Excluir');

  const el = $('#detailActions');
  const focused = document.activeElement?.dataset?.action;
  const hadFocus = el.contains(document.activeElement);
  el.innerHTML = html;
  if (hadFocus) el.querySelector(`[data-action="${focused}"]`)?.focus();
}

async function runAction(action, feedback = '') {
  const taskId = _taskId;
  if (!taskId) return;
  if (action === 'edit' || action === 'complete') {
    const input = _run && _run.outputs['task_input.json'];
    if (!input) {
      showToast('Não foi possível carregar os dados desta tarefa para edição');
      return;
    }
    const completing = action === 'complete';
    openEditForm(taskId, input, () => {
      if (taskId === _taskId) {
        showToast(completing ? 'Dados salvos. A tarefa já pode ser iniciada.' : 'Tarefa atualizada');
        refreshDrawer();
      }
    });
    return;
  }
  if (action === 'plan') {
    showPlan();
    return;
  }
  if (action === 'delete' && !await confirmAction({
    title: 'Excluir esta tarefa?',
    text: 'O histórico, os artefatos e a cópia local do repositório serão apagados, sem volta. '
      + 'A branch e o Pull Request no GitHub continuam lá.',
    confirmLabel: 'Excluir tarefa',
  })) return;
  $('#detailActions').querySelectorAll('button').forEach(b => { b.disabled = true; });
  try {
    if (action === 'start') await api.startRun(taskId);
    if (action === 'stop') await api.stopRun(taskId);
    if (action === 'approve' || action === 'reject') {
      await api.resolveCheckpoint(taskId, action, feedback);
      clearPlanDraft(taskId);
    }
    if (action === 'retry') {
      await api.retryRun(taskId);
      await refreshDrawer();
    }
    if (action === 'delete') {
      await api.deleteRun(taskId);
      runDeleted(taskId);
    }
  } catch (e) {
    showToast(e.message);
    if (_run) renderActions();
  }
}

function showPlan() {
  const checkpoint = _run.steps.map(s => s.extra.checkpoint).find(Boolean);
  if (checkpoint) openPlanModal(_taskId, checkpoint);
}

/* ── Etapas ── */
function renderStats() {
  const count = (...statuses) => _run.steps.filter(s => statuses.includes(s.status)).length;
  const done = count('done', 'skipped');
  const active = count('running', 'waiting');
  const stat = (value, label) => `<div class="detail-stat"><div class="detail-stat-val">${value}</div><div class="detail-stat-lbl">${label}</div></div>`;
  $('#detailStats').innerHTML = stat(done, 'concluídas') + stat(active, 'ativa')
    + stat(_run.steps.length - done - active, 'restantes') + stat(formatTokens(_run.tokens || 0), 'tokens');
}

function formatTokens(n) {
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
  return String(n);
}

/** Chave do botão "mostrar tudo" em foco dentro de ``container`` (para devolver o foco). */
function focusedLogToggle(container) {
  const active = document.activeElement;
  if (!active || !container.contains(active)) return undefined;
  return active.dataset?.logToggle;
}

function restoreLogToggleFocus(container, key) {
  if (!key) return false;
  const btn = container.querySelector(`[data-log-toggle="${CSS.escape(key)}"]`);
  if (!btn) return false;
  btn.focus({ preventScroll: true });
  return true;
}

function renderSteps() {
  const container = $('#detailSteps');
  const toggleKey = focusedLogToggle(container);
  const focused = document.activeElement?.closest?.('.step-card')?.dataset.step;
  container.innerHTML = KANBAN_PHASES.map(phase => {
    const steps = _run.steps.filter(s => phase.steps.includes(s.id));
    if (!steps.length) return '';
    const status = phaseStatus(steps);
    const label = { done: 'concluído', running: 'em andamento', waiting: 'aguardando você', error: 'erro' }[status] || 'pendente';
    return `<div class="phase-row">
      <div class="phase-dot ${status}"></div>
      <div class="phase-name">${phase.title}</div>
      <div class="phase-line"></div>
      <div class="phase-status">${label}</div>
    </div>${steps.map(renderStep).join('')}`;
  }).join('');
  if (restoreLogToggleFocus(container, toggleKey)) return;
  if (focused) $(`.step-card[data-step="${focused}"] .step-card-head`)?.focus({ preventScroll: true });
}

/** Enquanto espera o review no GitHub, a etapa está com o usuário, não com a esteira. */
function visibleStatus(step) {
  return step.extra.awaiting_review ? 'waiting' : (step.status || 'pending');
}

function phaseStatus(steps) {
  for (const status of ['error', 'waiting', 'running']) {
    if (steps.some(s => visibleStatus(s) === status)) return status;
  }
  const settled = steps.every(s => s.status === 'done' || s.status === 'skipped');
  return settled && steps.some(s => s.status === 'done') ? 'done' : 'pending';
}

function renderStep(step) {
  const status = visibleStatus(step);
  const { extra } = step;
  const open = _openSteps.has(step.id);
  const hasBody = step.logs.length > 0 || extra.retry_banner;

  let flag = '';
  if (extra.pr_round) flag = `<span class="attempt-badge">AJUSTE DO PR #${extra.pr_round}</span>`;
  if (extra.retry_badge) flag = `<span class="attempt-badge">RETRY #${extra.retry_badge}</span>`;
  if (extra.fail_badge) flag = '<span class="flag-fail">FALHA</span>';
  if (status === 'running' && step.attempt > 1) flag = `<span class="attempt-badge">tentativa ${step.attempt}</span>`;

  const icon = status === 'running' ? '<span class="step-spinner">\u21BB</span>' : (STATUS_ICON[status] || '');
  return `<div class="step-card ${status === 'running' ? 'active' : ''} ${status === 'waiting' ? 'waiting' : ''} ${open ? 'open' : ''}" data-step="${step.id}">
    <div class="step-card-head" tabindex="0" role="button" aria-expanded="${open}">
      <div class="step-icon ${status}">${icon}</div>
      <div class="step-card-info">
        <div class="step-card-title ${status === 'pending' ? 'pending' : ''}">${escapeHtml(step.title)}</div>
        <div class="step-card-sub">${escapeHtml(step.desc || '')}</div>
        ${liveLine(step, status)}
      </div>
      <div class="step-card-right">
        ${extra.checkpoint ? '<button type="button" class="btn-plan" data-open-plan>Abrir plano</button>' : ''}
        ${flag}
        <span class="type-badge ${step.type}">${TYPE_LABEL[step.type] || TYPE_LABEL.process}</span>
        <span class="step-time">${stepTime(step)}</span>
        <span class="step-chevron">${hasBody ? '\u25B6' : ''}</span>
      </div>
    </div>
    <div class="step-card-body">${step.logs.map((l, i) => logLine(l, '', `${step.id}:${i}`)).join('')}${retryBanner(extra.retry_banner)}</div>
  </div>`;
}

function retryBanner(banner) {
  if (!banner) return '';
  const gaps = (banner.gaps || []).map(g => `<li>${escapeHtml(g)}</li>`).join('');
  return `<div class="retry-banner"><strong>Tentativa ${banner.attempt} de ${banner.max}</strong><ul>${gaps}</ul></div>`;
}

function stepTime(step) {
  if (!step.started_at) return '-';
  const active = step.status === 'running' || step.status === 'waiting';
  const end = active ? Date.now() / 1000 : (step.ended_at || step.started_at);
  const secs = Math.max(0, Math.round(end - step.started_at));
  return Math.floor(secs / 60) + ':' + String(secs % 60).padStart(2, '0');
}

/* ── Linha ao vivo do agente (step.extra.agent_live) ── */
/** Estado calculado no navegador: vira "sem atividade" sem esperar o servidor. */
function liveState(live) {
  const quiet = Date.now() / 1000 - (live.last_activity_at || 0);
  if (live.idle || (live.idle_warn_s > 0 && quiet >= live.idle_warn_s)) return IDLE_STATE;
  if (live.phase === 'generating') return live.generating_label || LIVE_STATE.generating;
  return LIVE_STATE[live.phase] || 'em execução';
}

function liveTimes(live) {
  return `em execução ${formatElapsed(live.started_at)} · última atividade há ${formatElapsed(live.last_activity_at)}`;
}

/** Só o estado é anunciado pelo leitor de tela; os segundos mudam sem anúncio. */
function liveLine(step, status) {
  const live = step.extra.agent_live;
  if (status !== 'running' || !live) return '';
  const state = liveState(live);
  return `<div class="step-live ${state === IDLE_STATE ? 'idle' : ''}" role="status">`
    + `<span class="step-live-times" aria-live="off">${escapeHtml(liveTimes(live))}</span> · `
    + `<span class="step-live-state" aria-live="polite">${escapeHtml(state)}</span></div>`;
}

function updateLiveLine(step) {
  const box = $(`.step-card[data-step="${step.id}"] .step-live`);
  if (!box) return;
  const live = step.extra.agent_live;
  box.querySelector('.step-live-times').textContent = liveTimes(live);
  const state = liveState(live);
  const stateEl = box.querySelector('.step-live-state');
  if (stateEl.textContent === state) return;
  stateEl.textContent = state;
  box.classList.toggle('idle', state === IDLE_STATE);
}

function onStepsClick(e) {
  if (e.target.closest('[data-open-plan]')) {
    showPlan();
    return;
  }
  // O botão fica em .step-card-body: expandir a linha não abre nem fecha o card.
  const toggle = e.target.closest('[data-log-toggle]');
  if (toggle) {
    toggleLog(toggle);
    return;
  }
  const head = e.target.closest('.step-card-head');
  if (!head) return;
  const card = head.parentElement;
  const open = card.classList.toggle('open');
  head.setAttribute('aria-expanded', String(open));
  if (open) _openSteps.add(card.dataset.step);
  else _openSteps.delete(card.dataset.step);
}

function onLogsClick(e) {
  const toggle = e.target.closest('[data-log-toggle]');
  if (toggle) toggleLog(toggle);
}

/** Expande ou recolhe uma linha longa, no lugar (sem re-render), nas duas telas. */
function toggleLog(btn) {
  const key = btn.dataset.logToggle;
  if (!key) return;
  const expanded = !_expandedLogs.has(key);
  if (expanded) _expandedLogs.add(key);
  else _expandedLogs.delete(key);
  _root.querySelectorAll(`[data-log-toggle="${CSS.escape(key)}"]`).forEach(el => {
    el.closest('.log-line')?.classList.toggle('expanded', expanded);
    el.setAttribute('aria-expanded', String(expanded));
    el.textContent = expanded ? 'recolher' : 'mostrar tudo';
  });
}

function tick() {
  if (!_run) return;
  if (_run.status === 'running' || _run.status === 'waiting') $('#detailElapsed').textContent = runElapsed();
  for (const step of _run.steps) {
    if (step.status !== 'running' && step.status !== 'waiting') continue;
    const el = $(`.step-card[data-step="${step.id}"] .step-time`);
    if (el) el.textContent = stepTime(step);
    if (step.status === 'running' && step.extra && step.extra.agent_live) updateLiveLine(step);
  }
}

/* ── Logs ── */
/**
 * O servidor já escapa o que vem do agente (``&lt;``). Aqui tudo é escapado de novo, só os
 * realces permitidos viram markup e, por último, as entidades escapadas duas vezes voltam a
 * ser entidades: ``&lt;`` aparece como ``<`` literal, sem virar tag. Como isso vem depois
 * dos realces, um ``<span>`` escapado no servidor nunca vira realce de verdade. Logs antigos,
 * sem escape no servidor, continuam escapados uma vez.
 */
function logMessage(msg) {
  return escapeHtml(msg)
    .replace(
      /&lt;span class=&quot;(file|hi|ok|err)&quot;&gt;([\s\S]*?)&lt;\/span&gt;/g,
      '<span class="log-$1">$2</span>',
    )
    .replace(/&amp;(lt|gt|amp);/g, '&$1;');
}

/** Texto da mensagem sem as tags de realce: o que a pessoa lê. */
function plainLog(msg) {
  return msg.replace(/<span[^>]*>|<\/span>/g, '');
}

function plainLength(msg) {
  return plainLog(msg).length;
}

function isLongLog(msg) {
  return plainLength(msg) > LONG_LOG_CHARS || msg.includes('\n');
}

/** Primeira linha, cortada no limite, sem deixar uma entidade (``&lt;``) pela metade no fim. */
function logSummary(msg) {
  const firstLine = plainLog(msg).split('\n')[0];
  return firstLine.slice(0, LONG_LOG_CHARS).replace(/&[#a-zA-Z0-9]*$/, '');
}

function logLine(line, stepTitle = '', key = '') {
  const level = line.level || 'INFO';
  const msg = line.msg || '';
  let cls = 'log-line';
  let content = logMessage(msg);
  if (key && isLongLog(msg)) {
    // O texto completo fica sempre no DOM; o CSS mostra o resumo ou ele.
    const expanded = _expandedLogs.has(key);
    cls += expanded ? ' long expanded' : ' long';
    content = `<span class="log-msg-short">${logMessage(logSummary(msg))}\u2026</span>`
      + `<span class="log-msg-full">${content}</span>`
      + `<button type="button" class="log-toggle" data-log-toggle="${escapeHtml(key)}" aria-expanded="${expanded}">`
      + `${expanded ? 'recolher' : 'mostrar tudo'}</button>`;
  }
  return `<div class="${cls}">
    <span class="log-ts">${escapeHtml(line.ts || '')}</span>
    <span class="log-level ${level}">${level}</span>
    ${stepTitle ? `<span class="log-step">${escapeHtml(stepTitle)}</span>` : ''}
    <span class="log-msg">${content}</span>
  </div>`;
}

function renderLogs() {
  if (!_run || _tab !== 'logs') return;
  const withLogs = _run.steps.filter(s => s.logs.length);
  $('#logFilter').innerHTML = '<option value="">Todas as etapas</option>'
    + withLogs.map(s => `<option value="${s.id}">${escapeHtml(s.title)}</option>`).join('');
  $('#logFilter').value = _logFilter;

  const shown = withLogs.filter(s => !_logFilter || s.id === _logFilter);
  const lines = shown.flatMap(s => s.logs.map((l, i) => logLine(l, s.title, `${s.id}:${i}`)));
  $('#logTotal').textContent = `${lines.length} linha(s)`;
  const view = $('#logsView');
  const toggleKey = focusedLogToggle(view);
  const follow = isAtBottom(view);
  view.innerHTML = lines.join('') || '<div class="pane-empty">Os logs aparecem aqui quando a tarefa começar.</div>';
  if (follow) view.scrollTop = view.scrollHeight;
  restoreLogToggleFocus(view, toggleKey);
}

function isAtBottom(el) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 50;
}

/* ── Diff ── */
function parseDiff(text) {
  const files = [];
  for (const line of text.split('\n')) {
    if (line.startsWith('diff --git ') || !files.length) {
      const match = line.match(/ b\/(.+)$/);
      files.push({ path: match ? match[1] : 'alterações', lines: [], add: 0, del: 0, inHunk: false });
      if (match) continue;
    }
    const file = files[files.length - 1];
    if (line.startsWith('@@')) file.inHunk = true;
    if (!file.inHunk) continue;
    const cls = line.startsWith('@@') ? 'hunk' : line[0] === '+' ? 'add' : line[0] === '-' ? 'del' : '';
    if (cls === 'add') file.add += 1;
    if (cls === 'del') file.del += 1;
    file.lines.push(`<span class="diff-line ${cls}">${escapeHtml(line) || ' '}</span>`);
  }
  return files;
}

function renderDiff() {
  const diff = _run.outputs._diff || '';
  const files = diff.trim() ? parseDiff(diff) : [];
  $('#diffCount').textContent = files.length || '';
  if (!files.length) {
    $('#diffView').innerHTML = '<div class="pane-empty">O diff aparece aqui depois da etapa de implementação.</div>';
    return;
  }
  $('#diffView').innerHTML = files.map(f => `<details class="diff-file" open>
    <summary>
      <span class="diff-path">${escapeHtml(f.path)}</span>
      <span class="diff-add">+${f.add}</span>
      <span class="diff-del">\u2212${f.del}</span>
    </summary>
    <div class="diff-lines">${f.lines.join('') || '<span class="diff-line">Sem alteração de texto</span>'}</div>
  </details>`).join('');
}

/* ── Artefatos ── */
async function renderArtifacts() {
  const taskId = _taskId;
  const files = await api.fetchContextFiles(taskId).catch(() => []);
  if (taskId !== _taskId) return;
  const el = $('#detailArtifacts');
  const open = new Set([...el.querySelectorAll('details[open]')].map(d => d.dataset.name));
  el.innerHTML = files.length ? '<div class="artifacts-header">Artefatos gerados</div>' + files.map(f => `
    <details class="artifact-item" data-name="${escapeHtml(f.name)}" ${open.has(f.name) ? 'open' : ''}>
      <summary class="artifact-name">${escapeHtml(f.name)}</summary>
      <pre class="artifact-content">${escapeHtml(f.content)}</pre>
    </details>`).join('') : '';
}

/* ── Eventos ao vivo ── */
function onStepUpdate(data) {
  const idx = _run.steps.findIndex(s => s.id === data.id);
  if (idx < 0) return;
  const logsChanged = _run.steps[idx].logs.length !== data.logs.length;
  _run.steps[idx] = data;
  if (!_run.steps.some(s => s.extra.checkpoint)) closePlanModal();
  renderStats();
  renderSteps();
  if (logsChanged) renderLogs();
}

function onLogLine({ step_id: stepId, line }) {
  const step = _run.steps.find(s => s.id === stepId);
  if (!step) return;
  step.logs.push(line);
  if (step.logs.length === 1) {
    renderSteps();
  } else {
    const body = $(`.step-card[data-step="${stepId}"] .step-card-body`);
    const follow = isAtBottom(body);
    body.insertAdjacentHTML('beforeend', logLine(line, '', `${stepId}:${step.logs.length - 1}`));
    if (follow) body.scrollTop = body.scrollHeight;
  }
  renderLogs();
}

function onRunUpdate(data) {
  Object.assign(_run, data);
  renderHeader();
  renderActions();
  renderStats();
}
