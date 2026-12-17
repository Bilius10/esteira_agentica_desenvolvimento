/* Esteira Agêntica Local — cliente da UI de acompanhamento.
 * Coleta a tarefa (task-01), dispara a esteira e acompanha via SSE. */
'use strict';

const BADGE = {
  agent:   { cls: 'badge-agent',   label: '🤖 Agente' },
  process: { cls: 'badge-process', label: '⚙️ Processo' },
  ui:      { cls: 'badge-ui',      label: '🖥️ UI' },
};
const STATUS_ICON = { pending: '', running: '●', waiting: '⏸', done: '✓', error: '✕', skipped: '—' };
const PILL = {
  idle:    { cls: 'idle',    html: '– Aguardando' },
  running: { cls: 'running', html: '<div class="pulse"></div><span>Executando</span>' },
  waiting: { cls: 'waiting', html: '<span>⏸ Aguardando usuário</span>' },
  done:    { cls: 'done',    html: '✓ <span>Concluído</span>' },
  error:   { cls: 'error',   html: '✕ <span>Erro</span>' },
};

const state = {
  taskId: null,
  steps: [],              // [{id,num,title,desc,type,status,attempt,extra}]
  logs: {},               // step_id -> [{ts,level,msg}]
  openSteps: new Set(),
  es: null,
  running: false,
  timer: null,
  startMs: null,
  ci: null,
  diff: null,
  artifacts: [],
  skillDefaults: {},      // {agente: system_prompt_default} vindo do backend
  cpActive: false,        // modal de checkpoint aberto?
};

const $ = (id) => document.getElementById(id);

/* ───────────────────────── form / toggles ───────────────────────── */
function setupToggles() {
  ['toggleCheckpoint', 'toggleLint', 'toggleRetry'].forEach((id) => {
    $(id).addEventListener('click', () => {
      if ($(id).classList.contains('disabled')) return;
      $(id).classList.toggle('on');
    });
  });
}

let attachments = [];
function setupUpload() {
  const zone = $('uploadZone'), input = $('fileInput');
  zone.addEventListener('click', () => input.click());
  input.addEventListener('change', async () => {
    attachments = [];
    for (const f of input.files) {
      const text = await f.text();
      attachments.push(`### ${f.name}\n${text}`);
    }
    if (attachments.length) {
      zone.classList.add('has');
      zone.textContent = `📎 ${attachments.length} arquivo(s) anexado(s)`;
    } else {
      zone.classList.remove('has');
      zone.textContent = '📎 Anexar arquivos .md ou .txt com contexto extra';
    }
  });
}

/* ───────────────────────── skills dos agentes ───────────────────────── */
const AGENT_AV = { analyst: 'av-a', planner: 'av-p', coder: 'av-c', reviewer: 'av-r' };
const agentInitial = (name) => (name[0] || '?').toUpperCase();
const agentAvClass = (name) => AGENT_AV[name.toLowerCase()] || 'av-a';

async function loadAgentSkills() {
  let skills;
  try {
    skills = await (await fetch('/api/agents/skills')).json();
  } catch (e) { return; }
  state.skillDefaults = skills || {};
  const nav = $('agentNav');
  const box = $('agentSkills');
  nav.innerHTML = '';
  box.innerHTML = '';
  const agents = Object.keys(skills);
  agents.forEach((agent, i) => {
    const item = document.createElement('div');
    item.className = 'agent-nav-item' + (i === 0 ? ' active' : '');
    item.dataset.navAgent = agent;
    item.innerHTML =
      `<div class="agent-status" data-dot="${agent}"></div>` +
      `<div><div class="agent-name">${agent}</div>` +
      `<div class="agent-label" data-label="${agent}">padrão</div></div>`;
    item.addEventListener('click', () => selectAgent(agent));
    nav.appendChild(item);

    const ta = document.createElement('textarea');
    ta.dataset.agent = agent;
    ta.spellcheck = false;
    ta.value = skills[agent];
    ta.style.display = i === 0 ? '' : 'none';
    ta.addEventListener('input', () => {
      updateAgentState(agent, ta.value !== state.skillDefaults[agent]);
      if (agent === state.activeAgent) updateAgentFooter(agent, ta);
    });
    box.appendChild(ta);
  });
  if (agents.length) selectAgent(agents[0]);
  updateAgentsCount();
}

function selectAgent(agent) {
  state.activeAgent = agent;
  document.querySelectorAll('.agent-nav-item').forEach((n) =>
    n.classList.toggle('active', n.dataset.navAgent === agent));
  document.querySelectorAll('#agentSkills textarea').forEach((ta) => {
    ta.style.display = ta.dataset.agent === agent ? '' : 'none';
  });
  const av = $('agentAvatar');
  av.className = 'agent-avatar ' + agentAvClass(agent);
  av.textContent = agentInitial(agent);
  $('agentEditorTitle').textContent = agent;
  $('agentPath').textContent = `agents/${agent}/CLAUDE.md`;
  const ta = document.querySelector(`#agentSkills textarea[data-agent="${agent}"]`);
  if (ta) updateAgentFooter(agent, ta);
}

function updateAgentFooter(agent, ta) {
  const changed = ta.value !== state.skillDefaults[agent];
  const lbl = $('agentCustomLabel');
  lbl.textContent = changed ? '● customizado' : '○ padrão (CLAUDE.md)';
  lbl.classList.toggle('custom', changed);
  $('agentCharCount').textContent = `${ta.value.length} caracteres · agents/${agent}/CLAUDE.md`;
}

function updateAgentState(agent, changed) {
  const dot = document.querySelector(`.agent-status[data-dot="${agent}"]`);
  const lbl = document.querySelector(`.agent-label[data-label="${agent}"]`);
  if (dot) dot.classList.toggle('custom', changed);
  if (lbl) lbl.textContent = changed ? 'customizado' : 'padrão';
  updateAgentsCount();
}

function updateAgentsCount() {
  const tas = [...document.querySelectorAll('#agentSkills textarea')];
  const custom = tas.filter((ta) => ta.value !== state.skillDefaults[ta.dataset.agent]).length;
  const el = $('agentsCount');
  if (!el) return;
  el.textContent = custom
    ? `${custom} customizado${custom > 1 ? 's' : ''} · ${tas.length - custom} padrão`
    : 'system prompt por agente';
}

function restoreActiveAgent() {
  const agent = state.activeAgent;
  const ta = document.querySelector(`#agentSkills textarea[data-agent="${agent}"]`);
  if (!ta) return;
  ta.value = state.skillDefaults[agent] || '';
  updateAgentState(agent, false);
  updateAgentFooter(agent, ta);
}

/* ───────────────────────── overlays (página + drawer) ───────────────────────── */
function openAgentsPage() { $('agentsPage').classList.remove('hidden'); }
function closeAgentsPage() { $('agentsPage').classList.add('hidden'); }
function openSettingsDrawer() { $('settingsDrawer').classList.remove('hidden'); }
function closeSettingsDrawer() { $('settingsDrawer').classList.add('hidden'); }

function collectAgentPrompts() {
  const out = {};
  document.querySelectorAll('#agentSkills textarea').forEach((ta) => {
    const agent = ta.dataset.agent;
    const val = ta.value;
    // só envia se o usuário alterou o default
    if (val.trim() && val !== state.skillDefaults[agent]) out[agent] = val;
  });
  return out;
}

function collectInput() {
  const cognitiveBaseUrl = $('cognitiveBaseUrl').value.trim();
  const agentPrompts = collectAgentPrompts();
  return {
    title: $('title').value.trim(),
    description: $('description').value.trim(),
    attachments,
    repo_url: $('repoUrl').value.trim(),
    base_branch: $('baseBranch').value.trim() || 'main',
    model: $('model').value,
    effort: $('effort').value,
    ...(cognitiveBaseUrl ? { cognitive_base_url: cognitiveBaseUrl } : {}),
    ...(Object.keys(agentPrompts).length ? { agent_prompts: agentPrompts } : {}),
    settings: {
      checkpoint_enabled: $('toggleCheckpoint').classList.contains('on'),
      lint_enabled: $('toggleLint').classList.contains('on'),
      retry_max: 3,
    },
  };
}

function validate(input) {
  const missing = [];
  if (!input.title) missing.push('título');
  if (!input.description) missing.push('descrição');
  if (!input.repo_url) missing.push('URL do repositório');
  ['title', 'description', 'repoUrl'].forEach((id) => $(id).classList.remove('invalid'));
  if (!input.title) $('title').classList.add('invalid');
  if (!input.description) $('description').classList.add('invalid');
  if (!input.repo_url) $('repoUrl').classList.add('invalid');
  return missing;
}

function setFormEnabled(enabled) {
  ['repoUrl', 'baseBranch', 'model', 'effort', 'title', 'description', 'cognitiveBaseUrl'].forEach((id) => { $(id).disabled = !enabled; });
  document.querySelectorAll('#agentSkills textarea').forEach((ta) => { ta.disabled = !enabled; });
  ['toggleCheckpoint', 'toggleLint', 'toggleRetry'].forEach((id) => $(id).classList.toggle('disabled', !enabled));
  $('uploadZone').style.pointerEvents = enabled ? 'auto' : 'none';
}

/* ───────────────────────── run lifecycle ───────────────────────── */
async function startRun() {
  const input = collectInput();
  const missing = validate(input);
  if (missing.length) { $('formError').textContent = 'Preencha: ' + missing.join(', '); return; }
  $('formError').textContent = '';
  if (!input.cognitive_base_url) $('warnCognitive').style.display = '';

  let res;
  try {
    res = await fetch('/api/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
  } catch (e) { $('formError').textContent = 'Falha ao contatar o servidor.'; return; }
  if (!res.ok) { $('formError').textContent = 'Erro ao iniciar: ' + res.status; return; }

  const data = await res.json();
  state.taskId = data.task_id;
  $('topTaskName').textContent = input.title;
  setFormEnabled(false);
  setRunning(true);

  // Snapshot inicial (11 etapas pending) + stream de eventos.
  const snap = await (await fetch('/api/runs/' + state.taskId)).json();
  state.steps = snap.steps;
  state.logs = {};
  snap.steps.forEach((s) => { state.logs[s.id] = s.logs || []; });
  renderSteps();
  updateStats();
  openEventStream(snap.last_event_id || 0);
}

function setRunning(running) {
  state.running = running;
  const btn = $('runBtn');
  if (running) {
    btn.textContent = '⏹ Parar execução';
    btn.classList.add('stop');
    state.startMs = Date.now();
    state.timer = setInterval(tickTimer, 1000);
  } else {
    btn.textContent = '▶ Iniciar execução';
    btn.classList.remove('stop');
    if (state.timer) clearInterval(state.timer);
    state.timer = null;
  }
}

async function stopRun() {
  if (!state.taskId) return;
  try { await fetch('/api/runs/' + state.taskId + '/stop', { method: 'POST' }); } catch (e) {}
}

async function rerun() {
  if (!state.taskId || state.running) return;
  let res;
  try { res = await fetch('/api/runs/' + state.taskId + '/rerun', { method: 'POST' }); } catch (e) { return; }
  if (!res.ok) return;
  const data = await res.json();

  $('rerunBtn').classList.add('hidden');
  state.ci = null; state.diff = null; state.artifacts = [];
  state.taskId = data.task_id;
  $('topTaskName').textContent = data.task_input.title || '';
  setFormEnabled(false);
  setRunning(true);

  const snap = await (await fetch('/api/runs/' + state.taskId)).json();
  state.steps = snap.steps; state.logs = {};
  snap.steps.forEach((s) => { state.logs[s.id] = s.logs || []; });
  renderSteps(); updateStats();
  openEventStream(snap.last_event_id || 0);
}

async function loadRun(taskId) {
  if (state.running) return;
  if (state.es) state.es.close();
  state.taskId = taskId; state.ci = null; state.diff = null; state.artifacts = [];

  const snap = await (await fetch('/api/runs/' + taskId)).json();
  state.steps = snap.steps; state.logs = {};
  snap.steps.forEach((s) => { state.logs[s.id] = s.logs || []; });

  applyRun({ status: snap.status, title: snap.title, tokens: snap.tokens,
              started_at: snap.started_at, ended_at: snap.ended_at });
  renderSteps(); updateStats(); renderCI(); renderDiff(); renderArtifacts();
  openEventStream(0);
}

async function loadHistory() {
  let runs;
  try { runs = await (await fetch('/api/runs')).json(); } catch (e) { return; }
  if (!runs || !runs.length) return;

  const STATUS_ICON_H = { done: '✓', error: '✕', running: '●', idle: '–' };
  const el = $('historyList');
  if (!el) return;

  el.innerHTML = runs.slice(0, 8).map((r) => {
    const date = r.started_at
      ? new Date(r.started_at * 1000).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' })
      : '';
    return `<div class="history-item ${r.status}" data-id="${r.task_id}">` +
      `<span class="history-st">${STATUS_ICON_H[r.status] || '–'}</span>` +
      `<span class="history-title">${escapeHtml(r.title)}</span>` +
      `<span class="history-date">${date}</span></div>`;
  }).join('');

  $('historySection').classList.remove('hidden');
  el.querySelectorAll('.history-item').forEach((item) => {
    item.addEventListener('click', () => loadRun(item.dataset.id));
  });
}

function tickTimer() {
  if (!state.startMs) return;
  const s = Math.floor((Date.now() - state.startMs) / 1000);
  $('statTime').textContent =
    String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0');
}

function openEventStream(lastId) {
  if (state.es) state.es.close();
  const url = '/api/runs/' + state.taskId + '/events' + (lastId ? '?last_id=' + lastId : '');
  const es = new EventSource(url);
  state.es = es;
  es.onmessage = (ev) => {
    let event; try { event = JSON.parse(ev.data); } catch (e) { return; }
    handleEvent(event);
  };
  es.onerror = () => { /* reconecta automaticamente */ };
}

/* ───────────────────────── event handling ───────────────────────── */
function handleEvent(ev) {
  switch (ev.type) {
    case 'run':  applyRun(ev.run); break;
    case 'step': applyStep(ev.step); break;
    case 'log':  applyLog(ev.step_id, ev.line); break;
    case 'ci':   state.ci = ev.ci; renderCI(); break;
    case 'diff': state.diff = ev.diff; renderDiff(); break;
    case 'context': applyContext(ev.name, ev.content); break;
    case 'end':  if (state.es) state.es.close(); break;
  }
}

function applyRun(run) {
  const pill = $('topStatus');
  const p = PILL[run.status] || PILL.idle;
  pill.className = 'status-pill ' + p.cls;
  pill.innerHTML = p.html;
  if (run.title) $('topTaskName').textContent = run.title;
  $('statTokens').textContent = formatTokens(run.tokens || 0);

  if (['done', 'error'].includes(run.status)) {
    setRunning(false);
    if (run.ended_at && run.started_at) {
      const s = Math.round(run.ended_at - run.started_at);
      $('statTime').textContent =
        String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0');
    }
    if (run.status === 'done') toast('✅ Esteira concluída', false);
    if (run.status === 'error') toast('❌ Esteira interrompida com erro', true);
    setFormEnabled(true);
    if (state.taskId) $('rerunBtn').classList.remove('hidden');
  } else {
    $('rerunBtn').classList.add('hidden');
  }
}

function applyStep(step) {
  const idx = state.steps.findIndex((s) => s.id === step.id);
  if (idx >= 0) state.steps[idx] = { ...state.steps[idx], ...step };
  else state.steps.push(step);
  const merged = state.steps[state.steps.findIndex((s) => s.id === step.id)];
  if (step.status === 'running' || step.status === 'waiting' || step.status === 'error') {
    state.openSteps.add(step.id);
  }
  // Checkpoint: abre o modal quando o passo pausa aguardando aprovação; fecha quando sai desse estado.
  if (merged.status === 'waiting' && merged.extra && merged.extra.checkpoint) {
    if (!state.cpActive) openCheckpointModal(merged);
  } else if (state.cpActive && (!merged.extra || !merged.extra.checkpoint)) {
    closeCheckpointModal();
  }
  renderSteps();
  updateStats();
}

function applyLog(stepId, line) {
  (state.logs[stepId] = state.logs[stepId] || []).push(line);
  renderSteps();
  renderFullLogs();
  const el = $('body-' + stepId);
  if (el) { const lv = el.querySelector('.log-view'); if (lv) lv.scrollTop = lv.scrollHeight; }
}

/* ───────────────────────── rendering ───────────────────────── */
function logLineHtml(l) {
  return `<div class="log-line"><span class="log-ts">${l.ts}</span>` +
    `<span class="log-lvl-${l.level}">${l.level.padEnd(4)}</span>` +
    `<span class="log-msg">${l.msg}</span></div>`;
}

function renderLog(stepId) {
  const lines = state.logs[stepId] || [];
  if (!lines.length) return '';
  return '<div class="log-view">' + lines.map(logLineHtml).join('') + '</div>';
}

// As 6 fases da esteira (metadados de exibição; o backend só marca step.phase).
const PHASES = [
  { id: 'inicio',       icon: '▶',  title: 'Início do processamento' },
  { id: 'ambiente',     icon: '🖥️', title: 'Ambiente' },
  { id: 'agente',       icon: '🤖', title: 'Agente' },
  { id: 'pull_request', icon: '🔀', title: 'Pull request' },
  { id: 'validacao',    icon: '🕵️', title: 'Validação' },
  { id: 'concluida',    icon: '🏁', title: 'Concluída' },
];

function phaseStatus(steps) {
  if (steps.some((s) => s.status === 'error')) return 'error';
  if (steps.some((s) => s.status === 'running' || s.status === 'waiting')) return 'running';
  const settled = steps.filter((s) => s.status === 'done' || s.status === 'skipped');
  if (settled.length === steps.length && steps.some((s) => s.status === 'done')) return 'done';
  return 'pending';
}

function stepCardEl(step) {
  const st = step.status || 'pending';
  const open = state.openSteps.has(step.id);
  const b = BADGE[step.type] || BADGE.process;
  const hasBody = (state.logs[step.id] || []).length > 0 || (step.extra && step.extra.checkpoint);
  const time = stepTime(step);

  let flag = '';
  if (step.extra && step.extra.retry_badge) flag = `<div class="step-flag flag-retry">RETRY #${step.extra.retry_badge}</div>`;
  if (step.extra && step.extra.fail_badge) flag = `<div class="step-flag flag-fail">FALHA</div>`;
  if (st === 'running' && step.attempt > 1) flag = `<div class="step-flag flag-retry">attempt ${step.attempt}</div>`;

  const resumeBtn = (st === 'error' && state.taskId && !state.running)
    ? `<button class="btn-resume-step" data-resume-step="${step.id}" title="Retomar pipeline a partir deste passo">🔁 Retomar daqui</button>`
    : '';

  const card = document.createElement('div');
  card.className = 'step-card ' + st;
  card.innerHTML = `
    <div class="step-header" data-step="${step.id}">
      <div class="step-status ${st}">${STATUS_ICON[st] || ''}</div>
      <div class="step-info">
        <div class="step-title ${st === 'pending' ? 'pending' : ''}">${step.title}</div>
        <div class="step-desc">${step.desc}</div>
      </div>
      ${flag}
      ${resumeBtn}
      <div class="step-badge ${b.cls}">${b.label}</div>
      <div class="step-time">${time}</div>
      ${hasBody ? `<div class="step-chevron ${open ? 'open' : ''}">▶</div>` : '<div style="width:16px"></div>'}
    </div>
    <div class="step-body ${open ? 'open' : ''}" id="body-${step.id}">${renderBody(step)}</div>`;
  return card;
}

function renderSteps() {
  const c = $('stepsContainer');
  c.innerHTML = '';
  PHASES.forEach((ph) => {
    const steps = state.steps.filter((s) => s.phase === ph.id);
    if (!steps.length) return;
    const pst = phaseStatus(steps);
    const label = pst === 'done' ? 'concluído'
      : pst === 'running' ? 'em andamento…'
      : pst === 'error' ? 'erro' : 'aguardando';
    const head = document.createElement('div');
    head.className = 'phase ' + pst;
    head.innerHTML = `
      <div class="phase-dot ${pst}">${pst === 'done' ? '✓' : pst === 'error' ? '✕' : ph.icon}</div>
      <div class="phase-title">${ph.title}</div>
      <div class="phase-state ${pst}">${label}</div>`;
    c.appendChild(head);
    const wrap = document.createElement('div');
    wrap.className = 'phase-steps';
    steps.forEach((step) => wrap.appendChild(stepCardEl(step)));
    c.appendChild(wrap);
  });
  c.querySelectorAll('.step-header').forEach((h) => {
    h.addEventListener('click', () => {
      const id = h.getAttribute('data-step');
      if (state.openSteps.has(id)) state.openSteps.delete(id); else state.openSteps.add(id);
      renderSteps();
    });
  });
}

function renderBody(step) {
  if (step.extra && step.extra.checkpoint) return renderCheckpoint(step);
  if (step.extra && step.extra.escalation) return renderEscalation(step);
  let html = renderLog(step.id);
  if (step.extra && step.extra.retry_banner) html += renderRetryBanner(step.extra.retry_banner);
  return html;
}

function renderCheckpoint(step) {
  // O plano aparece no modal (popup). Aqui fica só o log + um atalho para reabri-lo.
  return `
    ${renderLog(step.id)}
    <div class="cp-inline">
      <span>⏸ Plano aguardando sua aprovação</span>
      <button type="button" data-cp-reopen="${step.id}">Abrir aprovação</button>
    </div>`;
}

function renderRetryBanner(b) {
  const gaps = (b.gaps || []).map((g) => `<li>${escapeHtml(g)}</li>`).join('');
  return `<div class="banner retry"><strong>Tentativa ${b.attempt} de ${b.max} — gaps identificados</strong><ul>${gaps}</ul>
    <div style="margin-top:6px; color:var(--muted)">↩ Relançando o Coder (sessão nova) com delta_task.json</div></div>`;
}

function renderEscalation(step) {
  const gaps = (step.extra.escalation.gaps || []).map((g) => `<li>${escapeHtml(g)}</li>`).join('');
  return `${renderLog(step.id)}<div class="banner fail"><strong>❌ Máximo de tentativas atingido</strong>
    <ul>${gaps}</ul></div>`;
}

function renderFullLogs() {
  const all = [];
  state.steps.forEach((s) => (state.logs[s.id] || []).forEach((l) =>
    all.push({ ...l, msg: `[${s.title}] ${l.msg}` })));
  $('fullLogs').innerHTML = all.map(logLineHtml).join('');
  $('fullLogs').scrollTop = $('fullLogs').scrollHeight;
}

function renderCI() {
  const el = $('ciContainer');
  if (!state.ci) { el.innerHTML = '<div class="placeholder">Aguardando abertura do Pull Request...</div>'; return; }
  const ci = state.ci;
  const jobs = (ci.jobs || []).map((j) =>
    `<div class="ci-job"><div class="ci-job-status ${j.status}"></div><div class="ci-job-name">${escapeHtml(j.name)}</div>` +
    `<div class="ci-job-dur">${j.duration_s ? j.duration_s + 's' : '—'}</div></div>`).join('');
  const statusMsg = ci.status === 'success'
    ? '<span style="color:var(--green)">✅ CI verde — PR pronto para revisão</span>'
    : ci.status === 'failure'
      ? '<span style="color:var(--red)">❌ CI falhou</span>'
      : '<span style="color:var(--muted)">PR aberto — aguardando CI...</span>';
  const errorCard = ci.error ? `
    <div class="banner fail" style="margin:8px 0 0">
      <strong>❌ CI falhou em: ${escapeHtml(ci.error.job)}</strong>
      <pre style="margin-top:6px; white-space:pre-wrap; color:var(--muted); font-size:11px">${escapeHtml(ci.error.log || '')}</pre>
      ${ci.pr_url ? `<a class="ci-link" href="${ci.pr_url}" target="_blank" rel="noopener">Ver log completo no GitHub ↗</a>` : ''}
    </div>` : '';
  el.innerHTML = `
    ${ci.pr_url ? `<div style="margin-bottom:10px">${statusMsg}</div>` : ''}
    <div class="ci-panel">
      <div class="ci-header">
        <div class="ci-title">${escapeHtml(ci.branch_name || '')}</div>
        ${ci.pr_url ? `<a class="ci-link" href="${ci.pr_url}" target="_blank" rel="noopener">Ver no GitHub ↗</a>` : ''}
      </div>
      <div class="ci-jobs">${jobs || '<div class="placeholder" style="padding:8px">sem jobs</div>'}</div>
    </div>
    ${errorCard}`;
}

function renderDiff() {
  const el = $('diffContainer');
  if (!state.diff) { el.innerHTML = '<div class="placeholder">Diff disponível após a etapa de codificação.</div>'; return; }
  el.innerHTML = '<div class="diff-view">' + renderUnifiedDiff(state.diff) + '</div>';
}

function renderUnifiedDiff(text) {
  const lines = text.split('\n');
  let html = '';
  lines.forEach((ln) => {
    let cls = '';
    if (ln.startsWith('+') && !ln.startsWith('+++')) cls = 'add';
    else if (ln.startsWith('-') && !ln.startsWith('---')) cls = 'del';
    else if (ln.startsWith('@@')) cls = 'hunk';
    else if (ln.startsWith('diff ') || ln.startsWith('+++') || ln.startsWith('---')) {
      html += `<div class="diff-file-head">${escapeHtml(ln)}</div>`; return;
    }
    html += `<span class="diff-line ${cls}">${escapeHtml(ln) || '&nbsp;'}</span>`;
  });
  return html;
}

/* ───────────────────────── stats ───────────────────────── */
function updateStats() {
  let done = 0, running = 0, pending = 0;
  state.steps.forEach((s) => {
    const st = s.status || 'pending';
    if (st === 'done' || st === 'skipped' || st === 'error') done++;
    else if (st === 'running' || st === 'waiting') running++;
    else pending++;
  });
  $('statDone').textContent = done;
  $('statRunning').textContent = running;
  $('statPending').textContent = pending;
}

function stepTime(step) {
  if (!step.started_at) return '—';
  const end = step.ended_at || (Date.now() / 1000);
  const s = Math.max(0, Math.round(end - step.started_at));
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}

function formatTokens(n) {
  if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
  return String(n);
}

/* ───────────────────────── checkpoint (modal de aprovação) ───────────────────────── */
function openCheckpointModal(step) {
  const cp = (step.extra && step.extra.checkpoint) || {};
  const plan = cp.steps || [];
  $('cpPlan').innerHTML = plan.map((p) =>
    `<div class="plan-item"><span class="plan-num">${p.order}.</span>` +
    `<span>${escapeHtml(p.action)} <code>${escapeHtml(p.file || '')}</code></span></div>`).join('')
    || '<div style="color:var(--muted);font-size:12px">O Planner não detalhou passos.</div>';
  $('cpBranch').innerHTML = cp.branch_name
    ? `Branch planejada: <code>${escapeHtml(cp.branch_name)}</code>` : '';
  setCheckpointAdjust(false);
  $('cpFeedback').value = '';
  $('checkpointModal').classList.remove('hidden');
  state.cpActive = true;
}

function closeCheckpointModal() {
  $('checkpointModal').classList.add('hidden');
  state.cpActive = false;
}

// Alterna entre a visão "Aprovar/Ajustar" e a visão de escrever o ajuste.
function setCheckpointAdjust(on) {
  $('cpAdjustBox').classList.toggle('hidden', !on);
  $('cpApprove').classList.toggle('hidden', on);
  $('cpAdjust').classList.toggle('hidden', on);
  $('cpSendAdjust').classList.toggle('hidden', !on);
  $('cpCancelAdjust').classList.toggle('hidden', !on);
  if (on) setTimeout(() => $('cpFeedback').focus(), 50);
}

async function sendCheckpoint(decision, feedback) {
  if (!state.taskId) return;
  closeCheckpointModal();
  try {
    await fetch('/api/runs/' + state.taskId + '/checkpoint', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision, feedback: feedback || '' }),
    });
  } catch (err) {}
}

function setupCheckpointModal() {
  $('cpApprove').addEventListener('click', () => sendCheckpoint('approve'));
  $('cpAdjust').addEventListener('click', () => setCheckpointAdjust(true));
  $('cpCancelAdjust').addEventListener('click', () => setCheckpointAdjust(false));
  $('cpSendAdjust').addEventListener('click', () => {
    const fb = $('cpFeedback').value.trim();
    if (!fb) { $('cpFeedback').focus(); return; }
    sendCheckpoint('reject', fb);
  });
  // Reabrir o modal a partir do aviso inline dentro do passo.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-cp-reopen]');
    if (!btn) return;
    const step = state.steps.find((s) => s.id === btn.getAttribute('data-cp-reopen'));
    if (step && step.extra && step.extra.checkpoint) openCheckpointModal(step);
  });

  // Retomar pipeline a partir de um step com erro.
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-resume-step]');
    if (!btn || state.running || !state.taskId) return;
    const stepId = btn.getAttribute('data-resume-step');
    let res;
    try { res = await fetch('/api/runs/' + state.taskId + '/resume/' + stepId, { method: 'POST' }); }
    catch (err) { return; }
    if (!res.ok) return;
    const data = await res.json();

    $('rerunBtn').classList.add('hidden');
    state.ci = null; state.diff = null; state.artifacts = [];
    state.taskId = data.task_id;
    $('topTaskName').textContent = data.task_input.title || '';
    setFormEnabled(false);
    setRunning(true);

    const snap = await (await fetch('/api/runs/' + state.taskId)).json();
    state.steps = snap.steps; state.logs = {};
    snap.steps.forEach((s) => { state.logs[s.id] = s.logs || []; });
    renderSteps(); updateStats();
    openEventStream(snap.last_event_id || 0);
  });
}

/* ───────────────────────── misc ───────────────────────── */
function escapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function toast(msg, isError) {
  const t = document.createElement('div');
  t.className = 'toast' + (isError ? ' error' : '');
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 5000);
}

function setupTabs() {
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
      document.querySelectorAll('.tab-content').forEach((t) => t.classList.remove('active'));
      tab.classList.add('active');
      $('tab-' + tab.getAttribute('data-tab')).classList.add('active');
    });
  });
}

// Consulta o backend para saber se os agentes rodam de verdade (CLI do Claude
// presente) ou em modo simulado, e reflete isso na UI — sem esconder a verdade.
async function updateSimBadge() {
  let health;
  try { health = await (await fetch('/api/health')).json(); } catch (e) { return; }
  const hint = $('agentModeHint');
  if (health.simulated) {
    $('simBadge').style.display = '';
    if (hint) { hint.textContent = '⚠ CLI do Claude ausente — agentes em modo simulado'; hint.classList.add('sim'); }
  } else {
    $('simBadge').style.display = 'none';
    if (hint) { hint.textContent = '✓ CLI do Claude detectado — agentes reais'; hint.classList.remove('sim'); }
  }
}

function init() {
  setupToggles();
  setupUpload();
  setupTabs();
  setupCheckpointModal();
  updateSimBadge();
  loadAgentSkills();
  $('openAgents').addEventListener('click', openAgentsPage);
  $('closeAgents').addEventListener('click', closeAgentsPage);
  $('restoreAgent').addEventListener('click', restoreActiveAgent);
  $('openSettings').addEventListener('click', openSettingsDrawer);
  $('closeSettings').addEventListener('click', closeSettingsDrawer);
  $('settingsDrawer').addEventListener('click', (e) => { if (e.target === $('settingsDrawer')) closeSettingsDrawer(); });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    closeSettingsDrawer();
    closeAgentsPage();
  });
  $('cognitiveBaseUrl').addEventListener('input', () => {
    $('warnCognitive').style.display = $('cognitiveBaseUrl').value.trim() ? 'none' : '';
  });
  $('runBtn').addEventListener('click', () => { state.running ? stopRun() : startRun(); });
  $('rerunBtn').addEventListener('click', rerun);
  loadHistory();
}
document.addEventListener('DOMContentLoaded', init);

/* ───────────────────────── artifacts (contexto .md) ───────────────────────── */
function applyContext(name, content) {
  const existing = state.artifacts.findIndex((a) => a.name === name);
  if (existing >= 0) state.artifacts[existing].content = content;
  else state.artifacts.push({ name, content });
  renderArtifacts();
}

function renderArtifacts() {
  const el = $('artifactsContainer');
  if (!state.artifacts.length) {
    el.innerHTML = '<div class="placeholder">Arquivos de contexto (.md) gerados pelos agentes aparecerão aqui.</div>';
    return;
  }
  el.innerHTML = state.artifacts.map((a) => {
    const icon = a.name.includes('analyst') ? '🔍' :
                 a.name.includes('planner') ? '📋' :
                 a.name.includes('coder') ? '💻' :
                 a.name.includes('test') ? '🧪' : '📄';
    const title = a.name.replace('.md', '').replace(/_/g, ' ');
    return `
      <div class="artifact-card">
        <div class="artifact-header" data-artifact="${a.name}">
          <span class="artifact-icon">${icon}</span>
          <span class="artifact-title">${escapeHtml(title)}</span>
          <span class="artifact-name">${escapeHtml(a.name)}</span>
          <span class="artifact-chevron">▶</span>
        </div>
        <div class="artifact-body hidden" id="artifact-${a.name.replace('.', '-')}">
          <pre class="artifact-content">${escapeHtml(a.content)}</pre>
        </div>
      </div>`;
  }).join('');

  el.querySelectorAll('.artifact-header').forEach((h) => {
    h.addEventListener('click', () => {
      const name = h.getAttribute('data-artifact');
      const bodyId = 'artifact-' + name.replace('.', '-');
      const body = $(bodyId);
      const chevron = h.querySelector('.artifact-chevron');
      if (body) {
        body.classList.toggle('hidden');
        if (chevron) chevron.classList.toggle('open', !body.classList.contains('hidden'));
      }
    });
  });
}
